import os
import json
import websockets
from typing import Dict
from bson import ObjectId
from redis.asyncio import Redis
from types import SimpleNamespace
from models.Survey import SurveyResponse
from modules.MongoWrapper import monet_db
from modules.ServerLogger import ServerLogger
from utils.Helper import Helper
from utils.ProbeCache import ProbeCache
from models.Survey import SurveyConfig, QuestionConfig  

from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from utils.db_switcher import get_survey_config, save_probe_response
websocket_router = APIRouter(prefix="/ws", tags=["websocket", "ai-qa"])
logger = ServerLogger()

active_connections: Dict[str, WebSocket] = {}
DbSurvey = monet_db.get_collection("surveys")
DbSurveyQuestion = monet_db.get_collection("survey-questions")

probes = {}
REDIS_URL = os.environ.get("REDIS_URL", "redis://localhost:6379/0")
PROBE_TTL = int(os.environ.get("PROBE_TTL", "3600"))

helper = Helper()
redis_client = Redis.from_url(REDIS_URL, decode_responses=False)
probe_cache = ProbeCache(redis_client, ttl=PROBE_TTL)


@websocket_router.websocket("/ai-qa")
async def websocket_ai_qa(websocket: WebSocket):
    await websocket.accept()
    
    try:
        while True:
            data = await websocket.receive_text()
            survey_response = SurveyResponse.model_validate_json(data)
            logger.info(f"Received: su_id={survey_response.su_id}, qs_id={survey_response.qs_id}")
        
            try:
                if helper._is_object_id(survey_response.su_id) and helper._is_object_id(survey_response.qs_id):
                    db_type = "mongo"
                elif helper._is_int_id(survey_response.su_id) and helper._is_int_id(survey_response.qs_id):
                    db_type = "mysql"
                else:
                    await websocket.send_json({
                        "error": True,
                        "message": "Invalid survey or question id format",
                        "code": 400
                    })
                    continue
                
                payload, error = await get_survey_config(
                    su_id=survey_response.su_id,
                    mo_id=survey_response.mo_id,      
                    qs_id=survey_response.qs_id,
                    db_type=db_type,
                    redis_client=redis_client
                )
                
                question_data = payload.get("question") or {}
                
                if error or not payload:
                    await websocket.send_json(error or {
                        "error": True,
                        "message": "Survey details not found",
                        "code": 404
                    })
                    continue
                
                # Probe state management
                current_key = f"{survey_response.su_id}-{survey_response.qs_id}-{survey_response.mo_id}"
                session_no = 0
                counter = 0
                
                cached_state = await probe_cache.get(current_key)
                
                if cached_state:
                    session_no = cached_state.get("session_no", 0)
                    counter = cached_state.get("counter", 0)
                    # increasing counter for every question if only increment on original question set this inside if block
                    counter += 1
                    
                    if (survey_response.question or "").strip() == (question_data.get("question", "") or "").strip():
                        session_no += 1
                        # clear user prev responses as new seession is being created
                        await probe_cache.delete(f"message_store:{current_key}")
                        
                # connect to websocket to probing microservice and collect response
                parsed_response = {}
                async with websockets.connect("wss://mind.monetanalytics.com/probe_engine/ws/ai-qa") as ws_client:
                    await ws_client.send(data)  

                    async for message in ws_client:
                        if isinstance(message, str):
                            raw_message = message
                            await websocket.send_text(message)
                        else:
                            raw_message = message.decode('utf-8') if hasattr(message, 'decode') else message
                            await websocket.send_bytes(message)
                        
                        try:
                            parsed_response = json.loads(raw_message)
                        except Exception as parse_error:
                            logger.error(f"Error parsing message: {parse_error}")
                            parsed_response = {"message": "error", "error": True}

                        # save response in db when message is streaming-ended
                        if parsed_response.get("message") == "streaming-ended":
                            new_state = {
                                "session_no": session_no,
                                "ended": True,
                                "mo_id":    survey_response.mo_id,
                                "su_id": survey_response.su_id,
                                "qs_id": survey_response.qs_id,
                                "simple_store": True,
                                "counter":counter or 0
                            }
                            await probe_cache.set(current_key, new_state)
                            await save_probe_response(
                                db_type=db_type, 
                                survey_response=survey_response, 
                                nsight_v2=parsed_response.get("response", {}), 
                                cached_state = new_state
                            )
                            logger.info(f"Response saved")
                            break

            except Exception as e:
                logger.error(f"Error in microservice WS communication: {e}")
                await websocket.send_json({
                    "error": True,
                    "message": str(e),
                    "code": 500
                })

    except WebSocketDisconnect:
        logger.info(f"Client disconnected")
    except Exception as e:
        logger.error(f"WebSocket error:")
        logger.error(e)
        await websocket.close(code=1011, reason="Internal server error")