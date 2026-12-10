import asyncio
import json
import os
import warnings
import uuid
import logging
from decimal import Decimal
from aws_sdk_bedrock_runtime.client import BedrockRuntimeClient, InvokeModelWithBidirectionalStreamOperationInput
from aws_sdk_bedrock_runtime.models import InvokeModelWithBidirectionalStreamInputChunk, BidirectionalInputPayloadPart, ValidationException
from aws_sdk_bedrock_runtime.config import Config
from smithy_aws_core.identity.environment import EnvironmentCredentialsResolver
import boto3
from boto3.dynamodb.types import TypeSerializer, TypeDeserializer
from boto3.dynamodb.conditions import Key
from datetime import datetime, date, timedelta, time
from zoneinfo import ZoneInfo
from opensearchpy import OpenSearch, RequestsHttpConnection
from requests_aws4auth import AWS4Auth
import sys
from pathlib import Path

from tools.update_open_event_tool import update_open_event_tool

sys.path.insert(0, str(Path(__file__).resolve().parent))
from s2s_events import S2sEvent
from tools.create_event_tool import create_event
from tools.delete_event_tool import delete_event
from tools.update_event_tool import update_event
from tools.read_events_tool import read_events
from tools.open_event_tool import open_event
from tools.scheduling_windows_tool import TOOL as WINDOWS_TOOL, SPEC as WINDOWS_SPEC, SchedulingWindows

# Suppress warnings
warnings.filterwarnings("ignore")

# Configure logging
logger = logging.getLogger(__name__)


def _json_default(value):
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, set):
        return list(value)
    raise TypeError(f"Object of type {value.__class__.__name__} is not JSON serializable")

ddb_client = boto3.client('dynamodb', region_name='us-east-1')
serializer = TypeSerializer()
deserializer = TypeDeserializer()
bedrock_client = boto3.client('bedrock-runtime', region_name='us-east-1')
memory_client = boto3.client('bedrock-agentcore', region_name='us-east-1')
lambda_client = boto3.client('lambda', region_name='us-east-1')

# Initialize OpenSearch client
os_host = "search-clarity-domain-act5b626lr54k4h722hub6uxhe.us-east-1.es.amazonaws.com"
credentials = boto3.Session().get_credentials()
awsauth = AWS4Auth(credentials.access_key, credentials.secret_key, 'us-east-1', 'es', session_token=credentials.token)
opensearch_client = OpenSearch(
    hosts = [{'host': os_host, 'port': 443}],
    http_auth = awsauth,
    use_ssl = True,
    verify_certs = True,
    connection_class = RequestsHttpConnection
)


class S2sSessionManager:
    """Manages bidirectional streaming with AWS Bedrock using asyncio"""
    
    def __init__(self, region, model_id, user_id, timezone):
        """Initialize the stream manager."""
        self.model_id = model_id
        self.region = region
        self.user_id = user_id
        self.timezone = timezone
        self.scheduling_windows = (
            SchedulingWindows(ddb_client, user_id, timezone)
            if os.environ.get("CLARITY_LOCAL_SCHEDULING_WINDOWS") == "1" else None
        )
        self._window_user_transcripts = {}
        self._window_lock = asyncio.Lock()
        
        # Audio and output queues with size limits to prevent memory issues
        self.audio_input_queue = asyncio.Queue(maxsize=100)  # Limit to 100 audio chunks (~2-3 seconds of audio)
        self.output_queue = asyncio.Queue(maxsize=200)  # Larger output queue for responses
        
        self.response_task = None
        self.audio_task = None
        self.stream = None
        self.is_active = False
        self.bedrock_client = None
        self._closing = False
        self._session_end_sent = False
        self._send_lock = asyncio.Lock()
        
        # Session information
        self.prompt_name = None  # Will be set from frontend
        self.content_name = None  # Will be set from frontend
        self.audio_content_name = None  # Will be set from frontend
        self.toolUseContent = ""
        self.toolUseId = ""
        self.toolName = ""
        self.end_conversation_requested = False
        self.content_generation_stage_by_id = {}
        self.conversation_history = []  # To store conversation history for context in tools
        self._conversation_history_flushed = False
        self._memory_client_token = str(uuid.uuid4())
        
        self.open_event_id = None  # To track open event for calendar tools
        self.open_event_pre_last_update = None  # Stores previous open event snapshot for one-step undo
        
        # Track active tool processing tasks
        self.tool_processing_tasks = set()

    def configure_local_window_tools(self, prompt_start):
        if self.scheduling_windows is None:
            return
        settings = prompt_start.setdefault("toolConfiguration", {})
        tools = settings.setdefault("tools", [])
        settings["tools"] = [
            tool for tool in tools if tool.get("toolSpec", {}).get("name") != WINDOWS_TOOL
        ] + [WINDOWS_SPEC]

    def observe_window_transcript(self, event_name, event_data):
        if self.scheduling_windows is None:
            return
        content_id = event_data.get("contentId")
        if not content_id:
            return
        if event_name == "contentStart" and event_data.get("role") == "USER":
            if self.content_generation_stage_by_id.get(content_id) == "FINAL":
                self._window_user_transcripts[content_id] = []
        elif content_id in self._window_user_transcripts and event_name == "textOutput":
            text = event_data.get("content")
            if isinstance(text, str) and event_data.get("role", "USER") == "USER":
                self._window_user_transcripts[content_id].append(text)
        elif content_id in self._window_user_transcripts and event_name == "contentEnd":
            chunks = self._window_user_transcripts.pop(content_id)
            if chunks:
                self.scheduling_windows.observe_user(" ".join(chunks))

    async def _emit_fatal_stream_error(self, message, code="BEDROCK_STREAM_FATAL"):
        """Emit a terminal stream error for websocket forwarding logic."""
        try:
            await self.output_queue.put(
                {
                    "event": {
                        "error": {
                            "message": message,
                            "code": code,
                            "fatal": True,
                        }
                    }
                }
            )
        except Exception:
            logger.error("Failed to enqueue fatal stream error event", exc_info=True)

    def _initialize_client(self):
        """
        Initialize the Bedrock client using EnvironmentCredentialsResolver.
        
        Credentials are managed by server.py which either:
        - Uses existing environment variables (local mode)
        - Fetches and refreshes credentials from IMDS (EC2 mode)
        """
        logger.info("Initializing Bedrock client with EnvironmentCredentialsResolver")
        
        config = Config(
            endpoint_uri=f"https://bedrock-runtime.{self.region}.amazonaws.com",
            region=self.region,
            aws_credentials_identity_resolver=EnvironmentCredentialsResolver(),
        )
        self.bedrock_client = BedrockRuntimeClient(config=config)
        logger.info("Bedrock client initialized successfully")


    async def initialize_stream(self):
        """Initialize the bidirectional stream with Bedrock."""
        try:
            if not self.bedrock_client:
                self._initialize_client()
        except Exception:
            self.is_active = False
            logger.error("Failed to initialize Bedrock client")
            raise

        try:
            # Initialize the stream
            self.stream = await self.bedrock_client.invoke_model_with_bidirectional_stream(
                InvokeModelWithBidirectionalStreamOperationInput(model_id=self.model_id)
            )
            self.is_active = True
            self._session_end_sent = False
            
            # Start listening for responses
            self.response_task = asyncio.create_task(self._process_responses())

            # Start processing audio input
            self.audio_task = asyncio.create_task(self._process_audio_input())
            
            # Wait a bit to ensure everything is set up
            await asyncio.sleep(0.1)
            
            logger.info("Stream initialized successfully")
            return self
        except Exception:
            self.is_active = False
            logger.error("Failed to initialize stream.")
            raise
    
    async def send_raw_event(self, event_data):
        """Send a raw event to the Bedrock stream."""
        try:
            if not self.stream or not self.is_active:
                logger.warning("Stream not initialized or closed")
                return

            event = event_data.get("event", {})
            event_name = next(iter(event.keys()), None)

            # Once sessionEnd is sent, drop any non-sessionEnd events.
            if self._session_end_sent and event_name != "sessionEnd":
                logger.debug(f"Dropping {event_name} after sessionEnd")
                return
            
            async with self._send_lock:
                if not self.stream:
                    return
                if self._session_end_sent and event_name != "sessionEnd":
                    return

                event_json = json.dumps(event_data)
                stream_event = InvokeModelWithBidirectionalStreamInputChunk(
                    value=BidirectionalInputPayloadPart(bytes_=event_json.encode('utf-8'))
                )
                await self.stream.input_stream.send(stream_event)

                # Mark session as ending immediately to stop any further queued input.
                if event_name == "sessionEnd":
                    self._session_end_sent = True
                    self.is_active = False
                    while not self.audio_input_queue.empty():
                        try:
                            self.audio_input_queue.get_nowait()
                        except asyncio.QueueEmpty:
                            break

            # Close session
            if event_name == "sessionEnd":
                await self.close()

        except ValidationException as e:
            if self._closing or self._session_end_sent:
                logger.info(f"Ignoring Bedrock ValidationException during shutdown: {e}")
                return
            logger.error(f"Bedrock validation error while sending event: {e}")
        except Exception:
            logger.error("Error sending event to Bedrock")
            # Don't close the stream on send errors, let Bedrock handle it
            # The response processing loop will detect if the stream is broken
    
    async def _process_audio_input(self):
        """Process audio input from the queue and send to Bedrock."""
        while self.is_active:
            try:
                # Get audio data from the queue
                data = await self.audio_input_queue.get()
                
                # Extract data from the queue item
                prompt_name = data.get('prompt_name')
                content_name = data.get('content_name')
                audio_bytes = data.get('audio_bytes')
                
                if not audio_bytes or not prompt_name or not content_name:
                    logger.warning("Missing required audio data properties")
                    continue

                if self._session_end_sent:
                    break

                # Create the audio input event
                audio_event = S2sEvent.audio_input(prompt_name, content_name, audio_bytes.decode('utf-8') if isinstance(audio_bytes, bytes) else audio_bytes)
                
                # Send the event
                await self.send_raw_event(audio_event)
                
            except asyncio.CancelledError:
                break
            except Exception:
                logger.error("Error processing audio.")
    
    def add_audio_chunk(self, prompt_name, content_name, audio_data):
        """Add an audio chunk to the queue."""
        # The audio_data is already a base64 string from the frontend
        try:
            self.audio_input_queue.put_nowait({
                'prompt_name': prompt_name,
                'content_name': content_name,
                'audio_bytes': audio_data
            })
        except asyncio.QueueFull:
            # Queue is full - drop this chunk to prevent backpressure
            # This is acceptable for real-time audio streaming
            logger.warning("Audio input queue full, dropping audio chunk to prevent backpressure")
            pass
    
    async def _process_responses(self):
        """Process incoming responses from Bedrock."""
        while self.is_active:
            try:            
                output = await self.stream.await_output()
                if not output or len(output) < 2 or output[1] is None:
                    if self._closing or self._session_end_sent:
                        logger.info("Response stream closed during shutdown")
                        break
                    logger.debug("Received empty/partial output frame from Bedrock; continuing")
                    continue

                receiver = output[1]
                result = await receiver.receive()
                if result is None or getattr(result, "value", None) is None:
                    if self._closing or self._session_end_sent:
                        logger.info("Received empty response during shutdown")
                        break
                    logger.debug("Received empty response from Bedrock; continuing")
                    continue
                
                if result.value and result.value.bytes_:
                    response_data = result.value.bytes_.decode('utf-8')
                    logger.debug(f"Received event: {response_data}")
                    
                    json_data = json.loads(response_data)
                    json_data["timestamp"] = int(datetime.now().timestamp() * 1000)  # Milliseconds since epoch
                    
                    event_name = None
                    if 'event' in json_data:
                        event_name = list(json_data["event"].keys())[0]
                        event_data = json_data["event"][event_name]
                        
                        if event_name == "contentStart":
                            content_id = event_data.get("contentId")
                            if content_id:
                                additional_model_fields = event_data.get("additionalModelFields")
                                if isinstance(additional_model_fields, str):
                                    try:
                                        additional_model_fields = json.loads(additional_model_fields)
                                    except json.JSONDecodeError:
                                        additional_model_fields = {}
                                if not isinstance(additional_model_fields, dict):
                                    additional_model_fields = {}
                                self.content_generation_stage_by_id[content_id] = additional_model_fields.get("generationStage")
                        
                        # Log contentEnd events for debugging
                        if event_name == "contentEnd":
                            content_end_data = event_data
                            content_id = content_end_data.get("contentId")
                            if content_id:
                                self.content_generation_stage_by_id.pop(content_id, None)
                            logger.debug(f"Received contentEnd: type={content_end_data.get('type')}, stopReason={content_end_data.get('stopReason')}, role={content_end_data.get('role', 'N/A')}")
                        
                        if event_name == "textOutput" and self.content_generation_stage_by_id.get(event_data.get("contentId")) == "FINAL":
                            print(f"👉 Transcription: ({event_data.get('role', 'N/A')}) {event_data.get('content', '')}", flush=True)
                            self.conversation_history.append({
                                "role": event_data.get("role", "N/A"),
                                "content": event_data.get("content", "")
                            })
                        
                        self.observe_window_transcript(event_name, event_data)

                        # Handle tool use detection
                        if event_name == 'toolUse':
                            self.toolUseContent = event_data
                            self.toolName = event_data['toolName']
                            self.toolUseId = event_data['toolUseId']
                            logger.info(f"Tool use detected: {self.toolName}, ID: {self.toolUseId}")
                        # Process tool use when content ends
                        elif event_name == 'contentEnd' and event_data.get('type') == 'TOOL':
                            prompt_name = event_data.get("promptName")
                            logger.debug("Starting tool processing in background")
                            # Process tool in background task to avoid blocking
                            task = asyncio.create_task(
                                self._handle_tool_processing(prompt_name, self.toolName, self.toolUseContent, self.toolUseId)
                            )
                            self.tool_processing_tasks.add(task)
                            task.add_done_callback(self.tool_processing_tasks.discard)
                    
                    # Put the response in the output queue for forwarding to the frontend
                    try:
                        # Use put_nowait to avoid blocking, but handle queue full gracefully
                        self.output_queue.put_nowait(json_data)
                    except asyncio.QueueFull:
                        # Queue is full - log warning but don't break the stream
                        # This can happen during high-throughput audio responses
                        logger.warning("Output queue full, dropping response to prevent backpressure")
                        # Continue processing instead of breaking the stream

            except asyncio.CancelledError:
                logger.debug("Response processing task cancelled")
                break
            except ValidationException as e:
                if self._closing or self._session_end_sent:
                    logger.info(f"ValidationException during shutdown, treating as expected: {e}")
                    break
                logger.error(f"Bedrock validation error: {e}")
                await self.output_queue.put({
                    "event": {"error": {"message": f"Validation error: {e}"}}
                })
                continue
            except AttributeError as e:
                if self._closing or self._session_end_sent:
                    logger.info(f"Ignoring response AttributeError during shutdown: {e}")
                    break
                logger.error(f"Unexpected response attribute error: {e}", exc_info=True)
                await self._emit_fatal_stream_error(
                    f"Unexpected response attribute error: {e}",
                    code="BEDROCK_STREAM_ATTRIBUTE_ERROR",
                )
                break

            except json.JSONDecodeError as ex:
                logger.error(f"JSON decode error in _process_responses: {ex}")
                await self.output_queue.put({"raw_data": response_data})
                # Don't break on JSON errors, continue processing
                continue
            except StopAsyncIteration:
                # Stream has ended normally
                logger.info("Bedrock stream has ended (StopAsyncIteration)")
                break
            except Exception as e:
                # Handle ValidationException and other errors
                error_str = str(e)
                if "ValidationException" in error_str:
                    logger.error(f"Bedrock validation error: {error_str}")
                    # Send error to client but don't break the stream
                    await self.output_queue.put({
                        "event": {"error": {"message": f"Validation error: {error_str}"}}
                    })
                    continue
                else:
                    logger.error(f"Error receiving response from Bedrock: {e}", exc_info=True)
                    await self._emit_fatal_stream_error(
                        f"Stream error from Bedrock: {error_str}",
                    )
                    # Only break on serious errors
                    break

        logger.info("Bedrock response processing loop ended")
        self.is_active = False
        if not self._closing:
            await self.close()

    async def _handle_tool_processing(self, prompt_name, tool_name, tool_use_content, tool_use_id):
        """Handle tool processing in background without blocking event processing"""
        try:
            logger.info(f"[Tool Processing] Starting: {tool_name} with ID: {tool_use_id}")
            toolResult = await self.processToolUse(tool_name, tool_use_content)
            logger.info(f"[Tool Processing] Completed: {tool_name}")
                
            # Send tool start event
            toolContent = str(uuid.uuid4())
            tool_start_event = S2sEvent.content_start_tool(prompt_name, toolContent, tool_use_id)
            await self.send_raw_event(tool_start_event)
            
            # Also send tool start event to WebSocket client
            tool_start_event_copy = tool_start_event.copy()
            tool_start_event_copy["timestamp"] = int(datetime.now().timestamp() * 1000)
            await self.output_queue.put(tool_start_event_copy)
            
            # Send tool result event
            if isinstance(toolResult, str):
                content_json_string = toolResult
            else:
                content_json_string = json.dumps(toolResult, default=_json_default)

            tool_result_event = S2sEvent.text_input_tool(prompt_name, toolContent, content_json_string)
            logger.debug(f"Tool result: {tool_result_event}")
            await self.send_raw_event(tool_result_event)
            
            # Also send tool result event to WebSocket client
            tool_result_event_copy = tool_result_event.copy()
            tool_result_event_copy["timestamp"] = int(datetime.now().timestamp() * 1000)
            await self.output_queue.put(tool_result_event_copy)

            # Send tool content end event
            tool_content_end_event = S2sEvent.content_end(prompt_name, toolContent)
            await self.send_raw_event(tool_content_end_event)
            
            # Also send tool content end event to WebSocket client
            tool_content_end_event_copy = tool_content_end_event.copy()
            tool_content_end_event_copy["timestamp"] = int(datetime.now().timestamp() * 1000)
            await self.output_queue.put(tool_content_end_event_copy)

            if tool_name.lower() == "end_conversation" and self.end_conversation_requested:
                await self._end_bedrock_conversation(prompt_name)
                await self.output_queue.put(
                    {
                        "type": "end_conversation",
                        "reason": "Tool requested conversation end",
                        "timestamp": int(datetime.now().timestamp() * 1000),
                    }
                )
            
        except Exception as e:
            logger.error(f"Error in tool processing: {e}", exc_info=True)

    async def _end_bedrock_conversation(self, prompt_name):
        """Gracefully end the current Bedrock conversation with contentEnd, promptEnd, and sessionEnd."""
        if self._session_end_sent or not self.stream:
            await self.close()
            return

        try:
            active_prompt_name = prompt_name or self.prompt_name

            # Explicitly end active audio input content before ending prompt/session.
            if active_prompt_name and self.audio_content_name and self.is_active:
                await self.send_raw_event(
                    S2sEvent.content_end(active_prompt_name, self.audio_content_name)
                )

            if active_prompt_name and self.is_active:
                await self.send_raw_event(S2sEvent.prompt_end(active_prompt_name))

            if not self._session_end_sent and self.is_active:
                await self.send_raw_event(S2sEvent.session_end())
            else:
                await self.close()
        except Exception:
            logger.error("Failed to send graceful end events to Bedrock", exc_info=True)
            await self.close()

    async def processToolUse(self, toolName, toolUseContent):
        """Return the tool result"""
        logger.debug(f"Tool Use Content: {toolUseContent}")

        tz = ZoneInfo(self.timezone)
        toolName = toolName.lower()
        content, result = None, None
        try:
            if toolUseContent.get("content"):
                # Parse the JSON string in the content field
                content = toolUseContent.get("content")  # Pass the JSON string directly to the agent
                logger.debug(f"Extracted query: {content}")
            
            # Simple toolUse to get system time in UTC
            if toolName == "getdatetool":
                result = {"result": (
                    datetime.now(tz)
                    .strftime('%A, %Y-%m-%d %I:%M:%S %p %Z')
                    .lstrip("0")
                    + f" in {self.timezone}"
                )}
            if toolName == "create_event":
                result = create_event(ddb_client, lambda_client, self.user_id, content, self.timezone)
            elif toolName == WINDOWS_TOOL and self.scheduling_windows is not None:
                async with self._window_lock:
                    result = await asyncio.to_thread(self.scheduling_windows.execute, content)
                result["tool_name"] = WINDOWS_TOOL
            elif toolName == "delete_event":
                result = delete_event(ddb_client, bedrock_client, opensearch_client, self.user_id, content, self.timezone)
            elif toolName == "read_events":
                result = read_events(ddb_client, self.user_id, content, self.timezone)
            elif toolName == "update_event":
                result = update_event(ddb_client, lambda_client, bedrock_client, opensearch_client, self.user_id, content, self.timezone)
            elif toolName == "open_event":
                self.open_event_pre_last_update = None
                result = open_event(ddb_client, bedrock_client, opensearch_client, self.user_id, content, self.timezone)
            elif toolName == "update_open_event":
                result = update_open_event_tool(
                    ddb_client,
                    lambda_client,
                    self.user_id,
                    content,
                    self.timezone,
                    self.open_event_id,
                    self.open_event_pre_last_update,
                )
                if result.get("action") == "update" and result.get("pre_update_snapshot"):
                    self.open_event_pre_last_update = {
                        "event_id": self.open_event_id,
                        "event_data": result.get("pre_update_snapshot"),
                    }
                elif result.get("action") == "undo":
                    self.open_event_pre_last_update = None
            elif toolName == "close_event":
                if self.open_event_id:
                    self.open_event_id = None
                    self.open_event_pre_last_update = None
                    result = {
                        "result": "Closed the event.",
                        "tool_name": "close_event"
                    }
                else:
                    result = {
                        "result": "No event is currently open. Please open an event before attempting to close it.",
                        "tool_name": "close_event"
                    }
            elif toolName == "end_conversation":
                self.end_conversation_requested = True
                result = {
                    "result": "Ending the conversation now.",
                    "tool_name": "end_conversation",
                    "end_conversation": True,
                }
            if not result:
                result = {"result": "no result found"}

            return result
        except Exception as ex:
            logger.error(f"[Tool Error] Exception in processToolUse for {toolName}: {ex}", exc_info=True)
            return {"result": "An error occurred while attempting to retrieve information related to the toolUse event."}

    def _build_memory_payload_from_history(self):
        """Build AgentCore conversational payload entries from final transcript turns."""
        payload = []
        has_user_turn = False

        for turn in self.conversation_history:
            if not isinstance(turn, dict):
                continue

            role = str(turn.get("role", "")).upper()
            if role not in {"USER", "ASSISTANT"}:
                continue

            content = turn.get("content", "")
            if content is None:
                continue

            text = str(content).strip()
            if not text:
                continue

            if role == "USER":
                has_user_turn = True

            if payload and payload[-1]["conversational"]["role"] == role:
                payload[-1]["conversational"]["content"]["text"] += f" {text}"
                continue

            payload.append(
                {
                    "conversational": {
                        "role": role,
                        "content": {
                            "text": text,
                        },
                    }
                }
            )

        return payload if has_user_turn else []

    async def _flush_conversation_history_to_memory(self):
        """Persist final conversation transcript to AgentCore Memory on a best-effort basis."""
        if self._conversation_history_flushed:
            logger.debug("Conversation history already flushed to AgentCore memory")
            return

        memory_id = os.environ.get("BEDROCK_AGENTCORE_MEMORY_ID")
        if not memory_id:
            logger.info("Skipping AgentCore memory persistence: BEDROCK_AGENTCORE_MEMORY_ID is not set")
            return

        payload = self._build_memory_payload_from_history()
        if not payload:
            logger.info("Skipping AgentCore memory persistence: no user/assistant transcript turns to persist")
            return

        self._conversation_history_flushed = True
        memory_session_id = self.prompt_name or f"voice_{uuid.uuid4().hex}"

        try:
            await asyncio.wait_for(
                asyncio.to_thread(
                    memory_client.create_event,
                    memoryId=memory_id,
                    actorId=self.user_id,
                    sessionId=memory_session_id,
                    eventTimestamp=datetime.now(ZoneInfo("UTC")),
                    payload=payload,
                    clientToken=self._memory_client_token
                ),
                timeout=3.0,
            )
            logger.info(
                "👉 Persisted %s conversation turns to AgentCore memory session %s",
                len(payload),
                memory_session_id,
            )
        except asyncio.TimeoutError:
            logger.error("Timed out while persisting conversation history to AgentCore memory", exc_info=True)
        except Exception:
            logger.error("Failed to persist conversation history to AgentCore memory", exc_info=True)
    
    async def close(self):
        """Close the stream properly."""
        if self._closing:
            logger.debug("Close already in progress, skipping duplicate call")
            return

        if (
            not self.is_active
            and self.stream is None
            and (self.response_task is None or self.response_task.done())
            and (self.audio_task is None or self.audio_task.done())
        ):
            logger.debug("Stream already closed, skipping cleanup")
            return

        self._closing = True
            
        logger.info("Closing Bedrock stream and cleaning up resources")
        try:
            self.is_active = False
            self._session_end_sent = True
            current_task = asyncio.current_task()
        
            # Cancel any ongoing tool processing tasks except the current task.
            other_tool_tasks = [
                task for task in self.tool_processing_tasks if task is not current_task
            ]
            for task in other_tool_tasks:
                if not task.done():
                    task.cancel()
        
            # Wait for non-current tool tasks to complete or be cancelled.
            if other_tool_tasks:
                await asyncio.gather(*other_tool_tasks, return_exceptions=True)
            self.tool_processing_tasks.clear()

            # Stop audio producer first
            if self.audio_task and not self.audio_task.done() and self.audio_task is not current_task:
                self.audio_task.cancel()
                await asyncio.gather(self.audio_task, return_exceptions=True)

            # Close stream input before touching response task so receive() can end naturally
            try:
                if self.stream:
                    await self.stream.input_stream.close()
            except Exception as e:
                logger.debug(f"Error closing stream input: {e}")

            # Give response task a short chance to exit naturally; cancel only as fallback
            if self.response_task and not self.response_task.done() and self.response_task is not current_task:
                try:
                    await asyncio.wait_for(self.response_task, timeout=1.0)
                except asyncio.TimeoutError:
                    logger.debug("Response task did not exit after input close; cancelling as fallback")
                    self.response_task.cancel()
                    await asyncio.gather(self.response_task, return_exceptions=True)

            await self._flush_conversation_history_to_memory()
        
            # Clear audio queue to prevent processing old audio data
            while not self.audio_input_queue.empty():
                try:
                    self.audio_input_queue.get_nowait()
                except asyncio.QueueEmpty:
                    break
        
            # Clear output queue
            while not self.output_queue.empty():
                try:
                    self.output_queue.get_nowait()
                except asyncio.QueueEmpty:
                    break
        
            # Reset tool use state
            self.toolUseContent = ""
            self.toolUseId = ""
            self.toolName = ""
            self.end_conversation_requested = False
        
            # Reset session information
            self.prompt_name = None
            self.content_name = None
            self.audio_content_name = None
            
            self.content_generation_stage_by_id.clear()
            self.conversation_history.clear()
        
            # Set stream/tasks to None to ensure they're properly cleaned up
            self.stream = None
            self.response_task = None
            self.audio_task = None
            self.open_event_id = None
            self.open_event_pre_last_update = None
            logger.info("Bedrock stream closed successfully")
        finally:
            self._closing = False
        
