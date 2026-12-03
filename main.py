from fastapi import FastAPI, Depends, HTTPException, Query, Header, APIRouter
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import RedirectResponse
from sqlalchemy import create_engine, Column, DateTime, String, Integer, text
from sqlalchemy.orm import declarative_base
from sqlalchemy.orm import sessionmaker, Session
from datetime import datetime, timezone
from dateutil import parser
from typing import List, Dict, Any, Optional, Union
from pydantic import BaseModel, Field
import json
import threading
import os
import httpx
import asyncio

try:
    from config import *
except ImportError:
    HOST = os.getenv("HOST", "0.0.0.0")
    PORT = int(os.getenv("PORT", "8000"))
    API_TITLE = os.getenv("API_TITLE", "ChuntFM Schedule API")
    API_VERSION = os.getenv("API_VERSION", "0.1.0")
    API_PREFIX = os.getenv("API_PREFIX", "/fm")
    SCHEDULE_API_NOW_ENDPOINT = os.getenv("SCHEDULE_API_NOW_ENDPOINT", "http://localhost:8000/schedule/now")
    JUKEBOX_API_ENDPOINT = os.getenv("JUKEBOX_API_ENDPOINT", "http://localhost:9000/jukebox/now-playing")
    RESTREAM_NOW_ENDPOINT = os.getenv("RESTREAM_NOW_ENDPOINT", "https://api.chunt.org/schedule/restream/now")
    WEBHOOK_KEYWORD = os.getenv("WEBHOOK_KEYWORD", "changeme")
    WEBHOOK_START_KEY = os.getenv("WEBHOOK_START_KEY", "connection_start")
    WEBHOOK_STOP_KEY = os.getenv("WEBHOOK_STOP_KEY", "connection_stop")
    LIVE_STATE_FILE = os.getenv("LIVE_STATE_FILE", os.path.join(os.path.dirname(os.path.abspath(__file__)), "live_state.json"))
    SLOTS_STATE_FILE = os.getenv("SLOTS_STATE_FILE", os.path.join(os.path.dirname(os.path.abspath(__file__)), "slots_state.json"))
    SLOTS_STALE_SECONDS = int(os.getenv("SLOTS_STALE_SECONDS", "30"))


app = FastAPI(
    title=API_TITLE, 
    version=API_VERSION,
    docs_url=f"{API_PREFIX}/docs" if API_PREFIX else "/docs",
    redoc_url=f"{API_PREFIX}/redoc" if API_PREFIX else "/redoc",
    openapi_url=f"{API_PREFIX}/openapi.json" if API_PREFIX else "/openapi.json"
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["*"],
)
router = APIRouter()
class ChannelResponse(BaseModel):
    id: int|str
    name: str
    description: str

class StreamItem(BaseModel):
    url: str
    backup_url: Optional[str] = None
    format: str
    bitrate: int
    quality: str
    default: Optional[bool] = None

class ChannelDetailResponse(BaseModel):
    id: int|str
    name: str
    description: str
    streams: List[StreamItem]

class NowPlayingItem(BaseModel):
    title: Optional[str] = None
    artist: Optional[str] = None
    show: Optional[str] = None
    source: Optional[str] = None
    start_time: Optional[str] = None
    end_time: Optional[str] = None

class ChannelStatus(BaseModel):
    state: str  # online, offline
    is_playing: bool


class RestreamInfo(BaseModel):
    source_channel: Optional[int] = None
    target_channels: List[int] = []
    current_item: Optional[NowPlayingItem] = None
    is_active: bool = False

class SlotItem(BaseModel):
    mount: str
    live: bool
    listen_url: Optional[str] = None

class SlotsUpdate(BaseModel):
    keyword: str
    host: str
    ip: Optional[str] = None
    port: int
    user: str
    slots: List[SlotItem]

class SlotsResponse(BaseModel):
    host: Optional[str] = None
    ip: Optional[str] = None
    port: Optional[int] = None
    user: Optional[str] = None
    slots: List[SlotItem] = []
    updated_at: Optional[str] = None
    stale: bool = True

def _read_slots_state() -> Dict[str, Any]:
    try:
        with open(SLOTS_STATE_FILE, "r") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}

def _write_slots_state(state: Dict[str, Any]):
    """Write to a temporary file and rename it, so readers never see a partial file."""
    tmp_path = f"{SLOTS_STATE_FILE}.{os.getpid()}.tmp"
    with open(tmp_path, "w") as f:
        json.dump(state, f)
    os.replace(tmp_path, SLOTS_STATE_FILE)

def _read_live_state() -> Dict[str, bool]:
    try:
        with open(LIVE_STATE_FILE, "r") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}

def _write_live_state(state: Dict[str, bool]):
    with open(LIVE_STATE_FILE, "w") as f:
        json.dump(state, f)


_cache: Dict[str, Any] = {}
_cache_times: Dict[str, float] = {}
CACHE_TTL_SECONDS = 30

async def fetch_json(url: str) -> Optional[Dict[str, Any]]:
    now = datetime.now(timezone.utc).timestamp()
    if url in _cache and (now - _cache_times.get(url, 0)) < CACHE_TTL_SECONDS:
        return _cache[url]
    try:
        async with httpx.AsyncClient() as client:
            response = await client.get(url, timeout=10.0)
            if response.status_code == 200:
                data = response.json()
                _cache[url] = data
                _cache_times[url] = now
                return data
    except Exception:
        pass
    return None

async def get_schedule_now() -> List[Dict[str, Any]]:
    data = await fetch_json(SCHEDULE_API_NOW_ENDPOINT)
    return data if data else []

async def get_jukebox_now() -> Optional[Dict[str, Any]]:
    return await fetch_json(JUKEBOX_API_ENDPOINT)

async def get_restream_now() -> Optional[Dict[str, Any]]:
    return await fetch_json(RESTREAM_NOW_ENDPOINT)

@router.get("/channels", response_model=List[ChannelResponse])
async def list_channels():
    return [ChannelResponse(id=ch["id"], name=ch["name"], description=ch["description"]) 
            for ch in FM_CHANNELS.values()]

def normalize_channel_id(channel_id: Union[int, str]) -> Union[int, str]:
    """Convert numeric string channel IDs to integers for FM_CHANNELS lookup."""
    if isinstance(channel_id, str) and channel_id.isdigit():
        return int(channel_id)
    return channel_id

@router.get("/channels/{channel_id}", response_model=ChannelDetailResponse)
async def get_channel(channel_id: Union[int, str]):
    channel_id = normalize_channel_id(channel_id)
    if channel_id not in FM_CHANNELS:
        raise HTTPException(status_code=404, detail="Channel not found")
    
    ch = FM_CHANNELS[channel_id]
    streams = [StreamItem(**stream) for stream in ch["streams"]]
    return ChannelDetailResponse(
        id=ch["id"],
        name=ch["name"],
        description=ch["description"],
        streams=streams
    )

@router.get("/channels/{channel_id}/now-playing")
async def get_channel_now_playing(channel_id: Union[int, str]):
    channel_id = normalize_channel_id(channel_id)
    if channel_id not in FM_CHANNELS:
        raise HTTPException(status_code=404, detail="Channel not found")
    
    ch = FM_CHANNELS[channel_id]
    
    # Restream channel
    if channel_id == "restream":
        restream_data = await get_restream_now()
        if restream_data and restream_data.get("stop"):
            stop_time = parser.parse(restream_data["stop"])
            now = datetime.now(timezone.utc)
            if (now - stop_time).total_seconds() <= 60:
                return [restream_data]
        return []
    
    # Special logic for channel 1
    if channel_id == 1:
        is_live = _read_live_state().get(str(channel_id), False)
        schedule_data = await get_schedule_now()

        if schedule_data and is_live:
            return schedule_data

        if schedule_data and not is_live:
            result = [{**item, "not_live": True} for item in schedule_data]
            restream_data = await get_restream_now()
            if restream_data and restream_data.get("stop"):
                stop_time = parser.parse(restream_data["stop"])
                now = datetime.now(timezone.utc)
                if (now - stop_time).total_seconds() <= 60:
                    result.append({**restream_data, "restream": True})
            return result

        if is_live:
            return [{"title": "unscheduled livestream w/ anon1111", "unscheduled": True, "start": None, "stop": None}]

        restream_data = await get_restream_now()
        if restream_data and restream_data.get("stop"):
            stop_time = parser.parse(restream_data["stop"])
            now = datetime.now(timezone.utc)
            if (now - stop_time).total_seconds() <= 60:
                return [{**restream_data, "restream": True}]

        return []
    
    # Jukebox mode for other channels
    if channel_id == 2:
        jukebox_data = await get_jukebox_now()
        if jukebox_data:
            return [jukebox_data]
        return []

    # Default
    return []
    

@router.get("/channels/{channel_id}/status", response_model=ChannelStatus)
async def get_channel_status(channel_id: Union[int, str]):
    """
    Get channel operational status.
    
    Returns:
        state: "online" if channel has current content, "offline" otherwise
        is_playing: True if channel's now-playing endpoint returns non-empty data
        
    The status is determined by checking the channel's now-playing endpoint - 
    if it returns any content, the channel is considered online and playing.
    """
    channel_id = normalize_channel_id(channel_id)
    if channel_id not in FM_CHANNELS:
        raise HTTPException(status_code=404, detail="Channel not found")

    # Get current now-playing data to determine status
    now_playing = await get_channel_now_playing(channel_id)
    is_playing = len(now_playing) > 0
    
    # Simple online/offline based on whether we have current content
    return ChannelStatus(
        state="online" if is_playing else "offline",
        is_playing=is_playing
    )

@router.get("/channels/{channel_id}/streams", response_model=List[StreamItem])
async def get_channel_streams(channel_id: Union[int, str]):
    channel_id = normalize_channel_id(channel_id)
    if channel_id not in FM_CHANNELS:
        raise HTTPException(status_code=404, detail="Channel not found")
    
    ch = FM_CHANNELS[channel_id]
    return [StreamItem(**stream) for stream in ch["streams"]]

@router.get("/channels/{channel_id}/stream/default", response_model=StreamItem)
async def get_channel_default_stream(channel_id: Union[int, str]):
    channel_id = normalize_channel_id(channel_id)
    if channel_id not in FM_CHANNELS:
        raise HTTPException(status_code=404, detail="Channel not found")
    
    ch = FM_CHANNELS[channel_id]
    for stream in ch["streams"]:
        if stream.get("default"):
            return StreamItem(**stream)
    
    # Fallback to first stream if no default set
    if ch["streams"]:
        return StreamItem(**ch["streams"][0])
    
    raise HTTPException(status_code=404, detail="No streams available")

@router.get("/channels/{channel_id}/stream/default/play",
           responses={
               302: {"description": "Redirect to default stream URL"},
               404: {"description": "Channel not found"}
           },
           response_class=RedirectResponse)
async def get_channel_default_stream_play(channel_id: Union[int, str]):
    """
    Play the default stream for a channel (via HTTP redirect).
    
    Args:
        channel_id: FM channel ID (1, 2, etc.)
    
    Returns HTTP 302 redirect to the actual stream URL. This allows clients
    to use stable API endpoints while the underlying stream URLs can change
    in configuration without breaking existing integrations.
    
    Use this endpoint directly in media players, browser audio elements, etc.
    Example: <audio src="/fm/channels/1/stream/default/play" controls>
    """
    channel_id = normalize_channel_id(channel_id)
    if channel_id not in FM_CHANNELS:
        raise HTTPException(status_code=404, detail="Channel not found")
    
    ch = FM_CHANNELS[channel_id]
    for stream in ch["streams"]:
        if stream.get("default"):
            return RedirectResponse(url=stream["url"], status_code=302)
    
    # Fallback to first stream if no default set
    if ch["streams"]:
        return RedirectResponse(url=ch["streams"][0]["url"], status_code=302)
    
    raise HTTPException(status_code=404, detail="No streams available")

@router.get("/channels/{channel_id}/stream/{quality}", response_model=StreamItem)
async def get_channel_quality_stream(channel_id: Union[int, str], quality: str):
    channel_id = normalize_channel_id(channel_id)
    if channel_id not in FM_CHANNELS:
        raise HTTPException(status_code=404, detail="Channel not found")
    
    ch = FM_CHANNELS[channel_id]
    for stream in ch["streams"]:
        if stream["quality"] == quality:
            return StreamItem(**stream)
    
    raise HTTPException(status_code=404, detail=f"No {quality} quality stream available")

@router.get("/channels/{channel_id}/stream/{quality}/play",
           responses={
               302: {"description": "Redirect to quality-specific stream URL"},
               404: {"description": "Channel not found or quality not available"}
           },
           response_class=RedirectResponse)
async def get_channel_quality_stream_play(channel_id: Union[int, str], quality: str):
    """
    Play a specific quality stream for a channel (via HTTP redirect).
    
    Args:
        channel_id: FM channel ID (1, 2, etc.)
        quality: Stream quality ("high", "low", "standard", etc.)
    
    Returns HTTP 302 redirect to the actual stream URL for the requested quality.
    This provides stable API endpoints while allowing stream URLs to change.
    
    Use this endpoint directly in media players for quality selection.
    Example: <audio src="/fm/channels/1/stream/high/play" controls>
    """
    channel_id = normalize_channel_id(channel_id)
    if channel_id not in FM_CHANNELS:
        raise HTTPException(status_code=404, detail="Channel not found")
    
    ch = FM_CHANNELS[channel_id]
    for stream in ch["streams"]:
        if stream["quality"] == quality:
            return RedirectResponse(url=stream["url"], status_code=302)
    
    raise HTTPException(status_code=404, detail=f"No {quality} quality stream available")


@router.get("/channels/{channel_id}/live")
async def get_channel_live(channel_id: Union[int, str]):
    channel_id = normalize_channel_id(channel_id)
    if channel_id not in FM_CHANNELS:
        raise HTTPException(status_code=404, detail="Channel not found")
    return {"live": _read_live_state().get(str(channel_id), False)}

@router.post("/channels/{channel_id}/live")
async def post_channel_live(channel_id: Union[int, str], body: Dict[str, Any]):
    channel_id = normalize_channel_id(channel_id)
    if channel_id not in FM_CHANNELS:
        raise HTTPException(status_code=404, detail="Channel not found")
    if body.get("keyword") != WEBHOOK_KEYWORD:
        raise HTTPException(status_code=403, detail="Invalid keyword")
    state = _read_live_state()
    if body.get(WEBHOOK_START_KEY):
        state[str(channel_id)] = True
    elif body.get(WEBHOOK_STOP_KEY):
        state[str(channel_id)] = False
    else:
        raise HTTPException(status_code=400, detail="Invalid action")
    _write_live_state(state)
    return {"live": state[str(channel_id)]}

@router.get("/channels/{channel_id}/slots", response_model=SlotsResponse)
async def get_channel_slots(channel_id: Union[int, str]):
    """
    Get the source slots of a channel as last reported by its streaming server.

    Returns:
        host, ip, port, user: where sources connect
        slots: one item per slot with its mount, live flag and listen URL
        updated_at: UTC time of the last report, null if there was none
        stale: True if the last report is older than SLOTS_STALE_SECONDS
    """
    channel_id = normalize_channel_id(channel_id)
    if channel_id not in FM_CHANNELS:
        raise HTTPException(status_code=404, detail="Channel not found")
    entry = _read_slots_state().get(str(channel_id))
    if not entry:
        return SlotsResponse()
    updated_at = parser.parse(entry["updated_at"])
    age = (datetime.now(timezone.utc) - updated_at).total_seconds()
    return SlotsResponse(**entry["data"], updated_at=entry["updated_at"], stale=age > SLOTS_STALE_SECONDS)

@router.post("/channels/{channel_id}/slots", response_model=SlotsResponse)
async def post_channel_slots(channel_id: Union[int, str], body: SlotsUpdate):
    channel_id = normalize_channel_id(channel_id)
    if channel_id not in FM_CHANNELS:
        raise HTTPException(status_code=404, detail="Channel not found")
    if body.keyword != WEBHOOK_KEYWORD:
        raise HTTPException(status_code=403, detail="Invalid keyword")
    data = body.model_dump(exclude={"keyword"})
    updated_at = datetime.now(timezone.utc).isoformat()
    state = _read_slots_state()
    state[str(channel_id)] = {"updated_at": updated_at, "data": data}
    _write_slots_state(state)
    return SlotsResponse(**data, updated_at=updated_at, stale=False)

app.include_router(router, prefix=API_PREFIX)

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host=HOST, port=PORT)