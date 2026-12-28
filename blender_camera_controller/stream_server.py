###############################################################################
# Camera Controller - Stream Server Module
# SPDX-License-Identifier: GPL-3.0-or-later
###############################################################################
import cv2 as cv
import hmac
import numpy as np
import time
import platform
import socket
import sys
from threading import Thread, Event
from collections import deque
import threading
from simplejpeg import encode_jpeg

try:
    from .streaming_settings import (
        CAPTURE_BACKEND_DEFAULT,
        JPEG_QUALITY_DEFAULT,
        JPEG_QUALITY_VALUES,
        normalize_capture_backend,
        normalize_jpeg_quality,
    )
    from .screen_capture_source import ScreenCaptureSource
    from . import quiet_threads, video_stream
except ImportError:  # Direct execution: python blender_camera_controller/stream_server.py
    from streaming_settings import (
        CAPTURE_BACKEND_DEFAULT,
        JPEG_QUALITY_DEFAULT,
        JPEG_QUALITY_VALUES,
        normalize_capture_backend,
        normalize_jpeg_quality,
    )
    from screen_capture_source import ScreenCaptureSource
    import quiet_threads
    import video_stream

_STREAM_SERVER_DEBUG = False
ACCESS_COOKIE = "bcc_access"
# Between looks for a new MJPEG client or capture area while no frame is needed.
IDLE_CAPTURE_WAIT_S = 0.1 if quiet_threads.NEEDED else 0.03

def _debug_print(*args, **kwargs):
    if _STREAM_SERVER_DEBUG:
        print(*args, **kwargs)

# Try to import Flask dependencies at module level
try:
    from flask import Flask, Response, render_template, send_file
    from werkzeug.serving import make_server
    FLASK_AVAILABLE = True
    _debug_print("[DEBUG] Flask dependencies imported successfully at module level")
except ImportError as e:
    print(f"[ERROR] Flask dependencies not available: {e}")
    Flask = None
    Response = None
    render_template = None
    make_server = None
    FLASK_AVAILABLE = False

def are_flask_dependencies_available():
    """Check if Flask dependencies are available"""
    return FLASK_AVAILABLE



def _import_production_server():
    """Import production server dependencies"""
    try:
        if platform.system() == 'Windows':
            from waitress import serve
            return serve, 'waitress'
        else:
            from gunicorn.app.base import BaseApplication
            return BaseApplication, 'gunicorn'
    except ImportError:
        return None, None

if platform.system() == 'Linux':
    from mss.linux import MSS
elif platform.system() == 'Darwin':  # macOS
    from mss.darwin import MSS
else:
    from mss.windows import MSS


# Boundary plus the headers of the next part, up to the blank line.
MJPEG_BOUNDARY = b'--frame\r\nContent-Type: image/jpeg\r\n\r\n'


def _mjpeg_part(jpeg_bytes):
    """Return one JPEG followed by the boundary and headers of the next part.

    Chromium (and Android WebView) only displays a multipart part after it
    has parsed the next part's headers. Sending them right after the image
    shows each frame immediately; otherwise the last frame before a static
    screen (DXGI publishes nothing new) never appears, and every frame is shown
    one frame late. The boundary delimits the JPEG, so no Content-Length.
    The stream must start with ``MJPEG_BOUNDARY``.
    """
    return jpeg_bytes + b'\r\n' + MJPEG_BOUNDARY


def _calculate_width_fill_geometry(
    source_width,
    source_height,
    client_width,
    client_height,
    max_output_long_edge=1920,
):
    """Return aspect crop and output size without ever enlarging the source.

    The returned tuple is ``(left, top, crop_width, crop_height,
    output_width, output_height)``. Client dimensions are treated as an upper
    bound for downscaling, not as a requested upscale resolution.
    """
    try:
        source_width = int(source_width)
        source_height = int(source_height)
        client_width = int(client_width)
        client_height = int(client_height)
    except (TypeError, ValueError, OverflowError):
        return None

    if min(source_width, source_height, client_width, client_height) <= 0:
        return None

    try:
        max_output_long_edge = max(0, int(max_output_long_edge or 0))
    except (TypeError, ValueError, OverflowError):
        max_output_long_edge = 0

    source_aspect = source_width / source_height
    client_aspect = client_width / client_height
    crop_left = 0
    crop_top = 0
    crop_width = source_width
    crop_height = source_height

    if abs(source_aspect - client_aspect) >= 0.01:
        if source_aspect > client_aspect:
            crop_width = max(1, min(source_width, int(source_height * client_aspect)))
            crop_left = max(0, (source_width - crop_width) // 2)
        else:
            crop_height = max(1, min(source_height, int(source_width / client_aspect)))
            crop_top = max(0, (source_height - crop_height) // 2)

    scale = min(
        1.0,
        client_width / crop_width,
        client_height / crop_height,
    )
    if max_output_long_edge > 0:
        scale = min(
            scale,
            max_output_long_edge / max(crop_width, crop_height),
        )

    output_width = max(1, min(crop_width, int(round(crop_width * scale))))
    output_height = max(1, min(crop_height, int(round(crop_height * scale))))

    return (
        crop_left,
        crop_top,
        crop_width,
        crop_height,
        output_width,
        output_height,
    )


class AdvancedFrameBuffer:
    """Thread-safe latest-frame publisher shared by every MJPEG client.

    The previous implementation also populated auxiliary queues even though
    clients always consumed ``current_frame`` directly. Keeping a single
    frame slot prevents stale-frame buildup and removes queue churn from
    the capture/encode hot path.
    """
    
    def __init__(self, maxsize=10, adaptive_sizing=True):
        self.current_frame = None
        
        # Threading and synchronization
        self.frame_lock = threading.RLock()  # Reentrant lock for nested calls
        self.buffer_condition = threading.Condition(self.frame_lock)
        
        # Client management
        self.clients = {}  # Dict with client metadata
        self.client_counter = 0
        
        # Buffer statistics and monitoring
        self.frame_count = 0
        self.dropped_frames = 0
        self.buffer_overflows = 0
        self.last_frame_time = time.monotonic()
        self.frame_timestamps = deque(maxlen=60)  # Last 60 frame times
        
        # Compatibility fields retained for diagnostics/configuration callers.
        # A latest-frame publisher always has exactly one logical slot.
        self.adaptive_sizing = False
        self.max_buffer_size = 1
        self.min_buffer_size = 1
        self.current_buffer_size = 1
        self.last_adaptation_time = time.monotonic()
        self.adaptation_interval = 0.0
        self.drop_strategy = "latest"
        self.target_buffer_ratio = 0.0
        
        # Performance metrics
        self.avg_buffer_fullness = 0.0
        self.peak_buffer_fullness = 0.0
        self.client_lag_tracking = {}
        
    def add_client(self, client_id, priority="normal", max_lag_ms=100):
        """Add a client with metadata and lag tracking"""
        with self.frame_lock:
            current_sequence = self.current_frame['sequence'] if self.current_frame else 0
            now = time.monotonic()
            self.clients[client_id] = {
                'id': client_id,
                'priority': priority,
                'max_lag_ms': max_lag_ms,
                'last_frame_time': now,
                'frames_served': 0,
                'frames_dropped': 0,
                'lag_samples': deque(maxlen=10),
                # Let a newly connected client receive the already published frame.
                'last_sequence_served': current_sequence - 1,
                'connected_time': now
            }
            self.client_counter += 1
            _debug_print(f"[BUFFER] Client {client_id} added (priority: {priority})")
            
    def remove_client(self, client_id):
        """Remove a client and cleanup its data"""
        with self.frame_lock:
            if client_id in self.clients:
                client = self.clients.pop(client_id)
                _debug_print(f"[BUFFER] Client {client_id} removed after {client['frames_served']} frames")
                
    def _calculate_buffer_metrics(self):
        """Return compatibility metrics for the single latest-frame slot."""
        main_size = 1 if self.current_frame is not None else 0
        priority_size = 0
        fullness_ratio = float(main_size)
        self.avg_buffer_fullness = (self.avg_buffer_fullness * 0.9) + (fullness_ratio * 0.1)
        self.peak_buffer_fullness = max(self.peak_buffer_fullness, fullness_ratio)
        
        return {
            'main_buffer_size': main_size,
            'priority_buffer_size': priority_size,
            'fullness_ratio': fullness_ratio,
            'avg_fullness': self.avg_buffer_fullness,
            'peak_fullness': self.peak_buffer_fullness
        }
    
    def put_frame(self, frame_data, priority="normal", timestamp=None):
        """Atomically publish a frame and wake clients waiting for a new sequence."""
        if timestamp is None:
            timestamp = time.monotonic()
            
        # Create frame packet with metadata
        frame_packet = {
            'data': frame_data,
            'timestamp': timestamp,
            'priority': priority,
            'sequence': self.frame_count,
            'served': False,
        }
        
        with self.buffer_condition:
            previous_frame = self.current_frame
            if previous_frame is not None and self.clients and not previous_frame['served']:
                self.dropped_frames += 1

            self.current_frame = frame_packet
            self.frame_count += 1
            self.last_frame_time = timestamp
            self.frame_timestamps.append(timestamp)
            self.buffer_condition.notify_all()
            return True
    
    def get_frame(self, client_id, timeout=0.05, allow_skip=True):
        """Get the latest frame for a specific client with lag tracking"""
        request_time = time.monotonic()
        deadline = request_time + max(0.0, timeout)

        with self.buffer_condition:
            client = self.clients.get(client_id)
            last_sequence_served = client.get('last_sequence_served', -1) if client else -1

            while True:
                if self.current_frame and self.current_frame['sequence'] > last_sequence_served:
                    frame_packet = self.current_frame
                    frame_packet['served'] = True
                    self._update_client_stats(client_id, frame_packet, time.monotonic())
                    return frame_packet

                remaining = deadline - time.monotonic()
                if remaining <= 0 or quiet_threads.requested():
                    return None

                self.buffer_condition.wait(timeout=remaining)
    
    def wake_clients(self):
        """Let the waiting clients reach ``quiet_threads.checkpoint()``."""
        with self.buffer_condition:
            self.buffer_condition.notify_all()

    def get_current_frame(self):
        """Get the current frame without removing from queue (legacy compatibility)"""
        with self.frame_lock:
            if self.current_frame:
                return self.current_frame['data']
        return None
    
    def _update_client_stats(self, client_id, frame_packet, request_time, is_fallback=False, is_latest=False):
        """Update client statistics"""
        if client_id not in self.clients:
            return
            
        client = self.clients[client_id]
        previous_sequence = client.get('last_sequence_served', -1)
        current_sequence = frame_packet.get('sequence', previous_sequence)
        skipped_frames = max(0, current_sequence - previous_sequence - 1)
        client['frames_served'] += 1
        client['frames_dropped'] += skipped_frames
        client['last_sequence_served'] = current_sequence
        client['last_frame_time'] = request_time
        
        if is_fallback:
            client['frames_dropped'] += 1
        
        # Calculate frame age (latency)
        frame_age = max(0.0, (request_time - frame_packet['timestamp']) * 1000)  # ms
        client['lag_samples'].append(frame_age)
    
    def get_buffer_stats(self):
        """Get comprehensive buffer statistics"""
        with self.frame_lock:
            metrics = self._calculate_buffer_metrics()
            
            # Calculate FPS from recent timestamps
            current_fps = 0.0
            if len(self.frame_timestamps) > 1:
                time_span = self.frame_timestamps[-1] - self.frame_timestamps[0]
                if time_span > 0:
                    current_fps = (len(self.frame_timestamps) - 1) / time_span
            
            # Client statistics
            client_stats = {}
            for client_id, client in self.clients.items():
                avg_lag = sum(client['lag_samples']) / len(client['lag_samples']) if client['lag_samples'] else 0
                client_stats[client_id] = {
                    'frames_served': client['frames_served'],
                    'frames_dropped': client['frames_dropped'],
                    'avg_lag_ms': avg_lag,
                    'drop_rate': client['frames_dropped'] / max(
                        1, client['frames_served'] + client['frames_dropped']
                    )
                }
            
            return {
                'total_frames': self.frame_count,
                'dropped_frames': self.dropped_frames,
                'buffer_overflows': self.buffer_overflows,
                'current_fps': current_fps,
                'buffer_metrics': metrics,
                'client_count': len(self.clients),
                'client_stats': client_stats,
                'buffer_size': self.current_buffer_size,
                'drop_strategy': self.drop_strategy
            }
    
    def configure_buffer(self, **kwargs):
        """Keep the legacy configuration API while enforcing latest-frame mode."""
        with self.frame_lock:
            self.drop_strategy = "latest"
            self.target_buffer_ratio = 0.0
            self.max_buffer_size = 1
            self.min_buffer_size = 1
            self.current_buffer_size = 1
            self.adaptive_sizing = False
            if kwargs:
                _debug_print("[BUFFER] Legacy preset mapped to fixed latest-frame mode")
    
    def flush_buffer(self, keep_current=True):
        """Drop the current latest-frame slot when explicitly requested."""
        with self.buffer_condition:
            flushed = 0
            if not keep_current:
                flushed = 1 if self.current_frame is not None else 0
                self.current_frame = None
                self.buffer_condition.notify_all()

            _debug_print(f"[BUFFER] Flushed {flushed} frames from buffer")
            return flushed

    def reset(self):
        """Reset frames, clients and counters for a clean server restart."""
        with self.buffer_condition:
            self.current_frame = None
            self.clients.clear()
            self.client_counter = 0
            self.frame_count = 0
            self.dropped_frames = 0
            self.buffer_overflows = 0
            self.last_frame_time = time.monotonic()
            self.frame_timestamps.clear()
            self.avg_buffer_fullness = 0.0
            self.peak_buffer_fullness = 0.0
            self.client_lag_tracking.clear()
            self.buffer_condition.notify_all()
    
    def get_client_count(self):
        """Get number of active clients"""
        with self.frame_lock:
            return len(self.clients)

class WebScreenStreamer:
    def __init__(
        self,
        host: str = '0.0.0.0',
        port: int = 8080,
        monitor: int = 1,
        area = None,
        resolution = None,
        quality: int = 100,
        show_fps: bool = True,
        target_fps: int = 60,  # Add FPS target
        use_production_server: bool = True,
        debug_logging: bool = False,
        max_output_long_edge: int = 1920,
        capture_backend: str = CAPTURE_BACKEND_DEFAULT,
        access_token: str | None = None,
    ):
        # Check if Flask dependencies are available
        if not FLASK_AVAILABLE:
            raise ImportError("Flask dependencies are not available")
        
        self.debug_logging = bool(debug_logging)
        global _STREAM_SERVER_DEBUG
        _STREAM_SERVER_DEBUG = self.debug_logging

        # Protect runtime settings shared by Blender's UI thread and the
        # capture/server threads. The capture loop takes one snapshot per frame.
        self.lock = threading.Lock()

        self.host = host
        self.port = port
        self.monitor_num = monitor
        self.area = area
        self.resolution = resolution
        self.quality = normalize_jpeg_quality(quality)
        self.show_fps = show_fps
        self.target_fps = target_fps
        self.max_output_long_edge = max(0, int(max_output_long_edge or 0))
        self.frame_time = 1.0 / target_fps  # Calculate target frame time
        self.capture_backend = normalize_capture_backend(capture_backend)
        self.capture_source = None
        running_inside_blender = 'bpy' in sys.modules
        self.use_production_server = use_production_server and not running_inside_blender
        if platform.system() == 'Linux' and running_inside_blender:
            try:
                cv.setNumThreads(1)
            except Exception:
                pass
        
        # Enhanced frame buffer for multiple clients
        self.shared_buffer = AdvancedFrameBuffer(maxsize=1, adaptive_sizing=False)
        
        # Threading variables
        self.is_running = Event()
        self.fps_counter = 0.0
        
        # FPS tracking
        self.last_fps_update = time.perf_counter()
        self.frame_count = 0
        
        # MJPEG FPS tracking
        self.mjpeg_fps_counter = 0.0
        self.mjpeg_frame_count = 0
        self.mjpeg_fps_start_time = time.time()
        self.mjpeg_last_update = time.time()
        self.mjpeg_clients = 0  # Track number of active clients
        self.mjpeg_last_frame_time = time.time()  # Track actual frame transmission time
        self.mjpeg_last_counted_sequence = -1
        self.mjpeg_stats_lock = threading.Lock()
        
        # Auto-reconnect settings
        self.auto_reconnect = True
        self.reconnect_attempts = 0
        self.max_reconnect_attempts = 5
        self.reconnect_delay = 2.0  # seconds
        self.last_client_activity = time.time()
        
        # Flask app with templates folder
        import os
        addon_dir = os.path.dirname(os.path.abspath(__file__))
        templates_dir = os.path.join(addon_dir, 'templates')
        
        self.app = Flask(__name__, template_folder=templates_dir)
        self.app.wsgi_app = quiet_threads.guard_wsgi(self.app.wsgi_app)
        
        # Configure Flask for production
        self.app.config.update(
            SEND_FILE_MAX_AGE_DEFAULT=0,  # Disable caching
            TEMPLATES_AUTO_RELOAD=False,   # Disable template reloading
            TESTING=False,
            DEBUG=False
        )
        
        # Access token (derived from the QR key): every page and the MJPEG stream
        # need ?t=<token> or the cookie set on the first authorised request.
        self.access_token = access_token

        @self.app.before_request
        def require_access_token():
            if not self.access_token:
                return None
            from flask import request
            if request.method == 'OPTIONS' or request.path == '/favicon.ico':
                return None
            supplied = request.args.get('t') or request.cookies.get(ACCESS_COOKIE) or ''
            if not hmac.compare_digest(supplied, self.access_token):
                return Response(
                    "Forbidden: open this page with Open Browser in Blender or from the Camera Controller app.",
                    status=403, mimetype='text/plain')
            request.environ['bcc_token_in_query'] = bool(request.args.get('t'))
            return None

        # Add CORS headers for dev mode support
        @self.app.after_request
        def after_request(response):
            from flask import request
            if self.access_token and request.environ.get('bcc_token_in_query'):
                response.set_cookie(ACCESS_COOKIE, self.access_token, httponly=True, samesite='Strict')
            response.headers['Access-Control-Allow-Origin'] = '*'
            response.headers['Access-Control-Allow-Headers'] = 'Content-Type,Authorization,X-Requested-With'
            response.headers['Access-Control-Allow-Methods'] = 'GET,PUT,POST,DELETE,OPTIONS'
            response.headers['Access-Control-Allow-Credentials'] = 'false'
            # Add cache control for streaming
            if '/stream' in response.headers.get('Location', ''):
                response.headers['Cache-Control'] = 'no-cache, no-store, must-revalidate, max-age=0'
                response.headers['Pragma'] = 'no-cache'
                response.headers['Expires'] = '0'
            return response
            
        self.setup_routes()
        
        # Add OPTIONS handler for CORS preflight requests
        @self.app.route('/<path:path>', methods=['OPTIONS'])
        def handle_options(path):
            from flask import jsonify
            response = jsonify({})
            response.headers['Access-Control-Allow-Origin'] = '*'
            response.headers['Access-Control-Allow-Headers'] = 'Content-Type,Authorization,X-Requested-With'
            response.headers['Access-Control-Allow-Methods'] = 'GET,PUT,POST,DELETE,OPTIONS'
            response.headers['Access-Control-Allow-Credentials'] = 'false'
            return response

        # Favicon and logo routes
        @self.app.route('/favicon.ico')
        def favicon():
            import os
            return send_file(os.path.join(self.app.template_folder, 'favicon.ico'), mimetype='image/x-icon')
        
        # Screen capture thread
        self.capture_thread = None
        self.fps_display_thread = None
        
        # Server control
        self.server = None
        self.server_thread = None
        self.production_server = None
        
        # Dynamic resolution tracker
        self.dynamic_resolution = (resolution is None)
        
        # Custom capture area for dynamic updates
        self._custom_capture_area = None
        
        # Client dimension/fit configuration for smart cropping
        self.client_fit = 'contain'
        self.client_w = None
        self.client_h = None

        # Optional H.264-over-UDP publisher (native engine). MJPEG keeps running
        # for older apps and as the app's fallback.
        self.video_publisher = None
        self.video_config = None
        self.video_status = {"state": "off", "message": "", "probe": {}}
        self.on_video_changed = None
        self._video_generation = 0
        self._native_failures = 0

    # -- H.264 video ------------------------------------------------------

    def configure_video(self, config):
        """Apply ``{codec, key}``; the native engine starts off-thread.

        ``on_video_changed`` is called (from a worker thread) when the offer to
        the app changes, so the caller can re-announce streaming on Blender's
        main thread.
        """
        config = dict(config or {})
        with self.lock:
            if config == self.video_config:
                return
            self.video_config = config
            self._native_failures = 0
            self._video_generation += 1
            generation = self._video_generation
            old = self.video_publisher
            self.video_publisher = None
        if old is not None:
            old.stop()
        if config.get("codec") != "H264":
            self.video_status = {"state": "off", "message": "", "probe": {}}
            self._notify_video_changed()
            return
        self.video_status = {"state": "probing", "message": "Starting the native engine...", "probe": {}}
        self._notify_video_changed()
        Thread(target=self._start_video_publisher, args=(config, generation),
               name="BCCVideoSetup", daemon=True).start()

    def _start_video_publisher(self, config, generation):
        with quiet_threads.worker(patience=2.0):  # starting a process can take a moment
            self._start_video_publisher_now(config, generation)

    def _start_video_publisher_now(self, config, generation):
        try:
            key = bytes.fromhex(config.get("key") or "")
        except ValueError:
            key = b""
        if len(key) != 32:
            self._install_video_publisher(generation, None, {
                "state": "error", "probe": {}, "message": "No video session key (start the server again)"})
            return
        native = video_stream.find_native_streamer()
        if native is None:
            self._install_video_publisher(generation, None, {
                "state": "error", "probe": {}, "engine": "native",
                "message": ("H.264 is not available on Linux (MJPEG only)"
                            if video_stream.platform_tag().startswith("linux")
                            else f"No native engine for {video_stream.platform_tag()} in this add-on")})
            return
        publisher = video_stream.NativeStreamerProcess(
            native, key, fps=self.target_fps,
            on_error=lambda message, g=generation: self._native_failed(g, message),
        )
        status = {"state": "ready", "probe": {}, "engine": "native", "message": "Native GPU engine"}
        self._install_video_publisher(generation, publisher, status)

    def _install_video_publisher(self, generation, publisher, status):
        with self.lock:
            stale = generation != self._video_generation
            if not stale:
                if publisher is not None:
                    publisher.start()
                    self.video_publisher = publisher
                self.video_status = status
        if stale:
            if publisher is not None:
                publisher.stop()
            return
        self._notify_video_changed()

    NATIVE_RESTART_LIMIT = 2

    def _native_failed(self, generation, message):
        """The engine stopped: restart it a couple of times, then offer MJPEG only."""
        with self.lock:
            if generation != self._video_generation or self.video_config is None:
                return
            # A crash long after the last one starts a fresh count.
            now = time.monotonic()
            if now - getattr(self, "_native_last_failure", 0.0) > 60.0:
                self._native_failures = 0
            self._native_last_failure = now
            self._native_failures += 1
            failures = self._native_failures
            config = dict(self.video_config)
            if failures > self.NATIVE_RESTART_LIMIT:
                old, self.video_publisher = self.video_publisher, None
                self.video_status = {"state": "error", "probe": {}, "engine": "native",
                                     "message": f"Native engine stopped: {message}"}
            else:
                self._video_generation += 1
                generation = self._video_generation
                old, self.video_publisher = self.video_publisher, None
        print(f"[Camera Controller] Native video engine stopped ({message}); "
              + ("phone uses MJPEG" if failures > self.NATIVE_RESTART_LIMIT else f"restarting ({failures})"))
        if old is not None:
            Thread(target=old.stop, daemon=True).start()
        if failures > self.NATIVE_RESTART_LIMIT:
            self._notify_video_changed()
            return
        Thread(target=self._start_video_publisher, args=(config, generation),
               name="BCCVideoRestart", daemon=True).start()

    def _notify_video_changed(self):
        callback = self.on_video_changed
        if callback is not None:
            try:
                callback()
            except Exception:
                pass

    def get_video_capability(self):
        publisher = self.video_publisher
        return publisher.capability() if publisher is not None else None

    def get_video_status(self):
        status = dict(self.video_status)
        publisher = self.video_publisher
        if publisher is not None:
            status["stats"] = dict(publisher.stats)
            status["client"] = publisher.subscriber_stats()
            status["subscribed"] = publisher.has_subscribers()
        return status

    def handle_video_message(self, msg_type, client_ip, data):
        """UDP-listener entry point for ``video_subscribe`` / ``video_unsubscribe``."""
        publisher = self.video_publisher
        if publisher is None:
            return
        if msg_type == "video_subscribe":
            publisher.handle_subscribe(client_ip, data)
        elif msg_type == "video_unsubscribe":
            publisher.handle_unsubscribe(client_ip, data)

    def set_capture_backend(self, backend):
        """Switch the preferred capture backend; the capture loop applies it next frame."""
        self.capture_backend = normalize_capture_backend(backend)
        source = self.capture_source
        if source is not None:
            source.set_backend(self.capture_backend)
        return self.capture_backend

    def get_capture_backend_status(self):
        """Return ``(active_backend, fallback_reason)`` of the running capture loop."""
        source = self.capture_source
        if source is None:
            return None, None
        return source.active_backend, source.fallback_reason

    def set_debug_logging(self, enabled: bool):
        self.debug_logging = bool(enabled)
        global _STREAM_SERVER_DEBUG
        _STREAM_SERVER_DEBUG = self.debug_logging

    def set_jpeg_quality(self, quality):
        """Atomically set the quality used by subsequently captured frames."""
        normalized_quality = normalize_jpeg_quality(quality)
        with self.lock:
            self.quality = normalized_quality
        return normalized_quality

    def get_jpeg_quality(self):
        """Return a thread-safe snapshot of the active JPEG quality."""
        with self.lock:
            return self.quality

    def _calculate_stream_resolution(self, width, height):
        """Limit encoded output size while preserving the captured crop area and aspect ratio."""
        try:
            width = int(width)
            height = int(height)
        except Exception:
            return None

        if width <= 0 or height <= 0:
            return None

        limit = self.max_output_long_edge
        if limit <= 0:
            return (width, height)

        long_edge = max(width, height)
        if long_edge <= limit:
            return (width, height)

        scale = limit / float(long_edge)
        scaled_width = max(1, int(round(width * scale)))
        scaled_height = max(1, int(round(height * scale)))
        return (scaled_width, scaled_height)

    def setup_routes(self):
        @self.app.route('/')
        def index():
            return render_template('stream_main.html')
        
        @self.app.route('/view')
        def stream_view():
            return render_template('stream_view.html')
        
        @self.app.route('/stream')
        def video_stream():
            _debug_print("[DEBUG] MJPEG stream endpoint accessed!")
            
            # Extract query parameters and store them on the server
            from flask import request
            fit = request.args.get('fit', 'contain')
            w = request.args.get('w', type=int)
            h = request.args.get('h', type=int)
            if fit not in {'contain', 'width_fill'}:
                fit = 'contain'
            if w is not None and w <= 0:
                w = None
            if h is not None and h <= 0:
                h = None
            
            with self.lock:
                self.client_fit = fit
                self.client_w = w
                self.client_h = h
                _debug_print(f"[DEBUG] Stream requested with fit={fit}, w={w}, h={h}")
            
            # Track client activity for auto-reconnect
            self.last_client_activity = time.time()
            
            # Track client connection for MJPEG FPS calculation
            self.mjpeg_clients += 1
            client_id = f"client_{self.mjpeg_clients}_{time.time()}"
            self.shared_buffer.add_client(client_id)
            
            _debug_print(f"[+] MJPEG client connected: {client_id}. Total clients: {self.mjpeg_clients}")
            _debug_print(f"[DEBUG] Shared buffer client count: {self.shared_buffer.get_client_count()}")
            _debug_print(f"[DEBUG] Current buffer frame available: {self.shared_buffer.get_current_frame() is not None}")
            
            def generate_wrapper():
                """Wrapper for the generator to handle waitress compatibility"""
                try:
                    with quiet_threads.worker(self.shared_buffer.wake_clients):
                        for chunk in self.generate_frames_shared(client_id):
                            yield chunk
                except Exception as e:
                    print(f"[ERROR] Stream generator error: {e}")
                    # Send error frame
                    error_frame = b'\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x01\x00H\x00H\x00\x00\xff\xdb\x00C\x00\x08\x06\x06\x07\x06\x05\x08\x07\x07\x07\t\t\x08\n\x0c\x14\r\x0c\x0b\x0b\x0c\x19\x12\x13\x0f\x14\x1d\x1a\x1f\x1e\x1d\x1a\x1c\x1c $.\' ",#\x1c\x1c(7),01444\x1f\'9=82<.342\xff\xc0\x00\x11\x08\x00\x01\x00\x01\x01\x01\x11\x00\x02\x11\x01\x03\x11\x01\xff\xc4\x00\x14\x00\x01\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x08\xff\xc4\x00\x14\x10\x01\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\xff\xda\x00\x0c\x03\x01\x00\x02\x11\x03\x11\x00\x3f\x00\xaa\xff\xd9'
                    yield _mjpeg_part(error_frame)
            
            # Create response with proper headers for waitress compatibility
            response = Response(
                generate_wrapper(),
                mimetype='multipart/x-mixed-replace; boundary=frame',
                direct_passthrough=True  # Important for waitress
            )
            
            # Set headers optimized for streaming
            response.headers.update({
                'Cache-Control': 'no-cache, no-store, must-revalidate, max-age=0',
                'Pragma': 'no-cache',
                'Expires': '0',
                'Connection': 'keep-alive',
                'Transfer-Encoding': 'chunked'  # Explicit chunked encoding
            })
            
            return response
        
        @self.app.route('/debug-info')
        def debug_info():
            """Debug endpoint to check server status"""
            with self.lock:
                res = self.resolution
                jpeg_quality = self.quality
            return {
                'capture_fps': self.fps_counter,
                'mjpeg_fps': self.mjpeg_fps_counter,
                'is_running': self.is_running.is_set(),
                'clients': self.mjpeg_clients,
                'buffer_clients': self.shared_buffer.get_client_count(),
                'has_current_frame': self.shared_buffer.get_current_frame() is not None,
                'resolution': res,
                'quality': jpeg_quality,
                'target_fps': self.target_fps,
                'server_type': 'production' if self.use_production_server else 'development'
            }
        
        @self.app.route('/test-stream')
        def test_stream():
            """Simple test page to verify MJPEG stream works"""
            return '''
            <!DOCTYPE html>
            <html>
            <head><title>MJPEG Stream Test</title></head>
            <body style="background: #000; margin: 0; padding: 20px;">
                <h1 style="color: white;">MJPEG Stream Test</h1>
                <img src="/stream" style="max-width: 100%; border: 2px solid #0f0;" />
                <p style="color: white;">If you see a live video above, the MJPEG stream is working correctly.</p>
                <script>
                    setInterval(() => {
                        fetch('/debug-info')
                        .then(r => r.json())
                        .then(d => {
                            document.title = `FPS: ${d.capture_fps.toFixed(1)} | MJPEG: ${d.mjpeg_fps.toFixed(1)} | Clients: ${d.clients}`;
                        });
                    }, 1000);
                </script>
            </body>
            </html>
            '''
        
        @self.app.route('/status')
        def status():
            # Get current capture area
            current_area = None
            with self.lock:
                res = self.resolution
                custom_area = self._custom_capture_area
            if custom_area:
                current_area = (custom_area['width'], custom_area['height'])
            elif res:
                current_area = res
            else:
                current_area = (800, 600)  # Default
                
            return {
                'fps': self.fps_counter,
                'mjpeg_fps': self.mjpeg_fps_counter,
                'clients': self.shared_buffer.get_client_count(),
                'resolution': res if res else [800, 600],
                'capture_area': current_area,
                'running': self.is_running.is_set(),
                'reconnect_status': self.get_reconnect_status(),
                'server_type': 'production' if self.use_production_server else 'development'
            }
        
        @self.app.route('/shutdown', methods=['POST'])
        def shutdown():
            self.shutdown_server()
            return 'Server shutting down...'

    def generate_frames_shared(self, client_id):
        """Generate frames for a specific client using shared buffer"""
        frame_interval = 1.0 / max(1, self.target_fps)
        frame_timeout = max(frame_interval * 2.0, 0.05)
        frames_sent = 0
        
        _debug_print(f"[DEBUG] Starting frame generation for {client_id}")
        
        try:
            yield MJPEG_BOUNDARY
            while self.is_running.is_set():
                quiet_threads.checkpoint()
                try:
                    # Get frame from shared buffer
                    frame_packet = self.shared_buffer.get_frame(client_id, timeout=frame_timeout)
                    
                    if frame_packet is None:
                        # Keep the last real frame on the client instead of injecting synthetic black frames.
                        continue

                    frame_data = frame_packet['data']
                    
                    # Yield the frame to the client with proper MJPEG format
                    yield _mjpeg_part(frame_data)
                    frames_sent += 1
                    
                    # Debug every 30 frames
                    if frames_sent % 30 == 0:
                        _debug_print(f"[DEBUG] {client_id} sent {frames_sent} frames")
                    
                    # Count each published MJPEG frame only once globally, regardless of client count.
                    current_time = time.time()
                    with self.mjpeg_stats_lock:
                        frame_sequence = frame_packet.get('sequence', -1)
                        if frame_sequence > self.mjpeg_last_counted_sequence:
                            self.mjpeg_last_counted_sequence = frame_sequence
                            self.mjpeg_frame_count += 1
                            self.mjpeg_last_frame_time = current_time

                        if current_time - self.mjpeg_last_update >= 1.0:
                            self.mjpeg_fps_counter = self.mjpeg_frame_count / (current_time - self.mjpeg_last_update)
                            _debug_print(f"[DEBUG] MJPEG FPS: {self.mjpeg_fps_counter:.2f}")
                            self.mjpeg_frame_count = 0
                            self.mjpeg_last_update = current_time

                except Exception as e:
                    print(f"[!] Error in generate_frames_shared for {client_id}: {e}")
                    import traceback
                    traceback.print_exc()
                    break
        finally:
            # Clean up client when generator exits
            _debug_print(f"[-] Client {client_id} disconnected after {frames_sent} frames")
            self.mjpeg_clients = max(0, self.mjpeg_clients - 1)
            self.shared_buffer.remove_client(client_id)

    def screen_capture_loop(self):
        """Single screen capture loop that feeds the shared buffer"""
        _debug_print("[DEBUG] Starting screen capture loop...")
        
        try:
            with MSS() as sct:
                monitors = sct.monitors
                _debug_print(f"[DEBUG] Found {len(monitors)} monitors")
                
                # Initialize capture area
                try:
                    capture_area = self._get_current_capture_area(monitors)
                    _debug_print(f"[DEBUG] Initial capture area: {capture_area}")
                except Exception as e:
                    print(f"[ERROR] Failed to get capture area: {e}")
                    # Fallback to monitor 1 full screen
                    if len(monitors) > 1:
                        capture_area = monitors[1]
                        _debug_print(f"[DEBUG] Using fallback monitor 1: {capture_area}")
                    else:
                        print(f"[ERROR] No monitors available")
                        return
                
                # Set initial resolution
                with self.lock:
                    if self.resolution is None:
                        self.resolution = self._calculate_stream_resolution(
                            capture_area['width'],
                            capture_area['height']
                        )
                        _debug_print(f"[DEBUG] Set resolution to: {self.resolution}")
                
                capture_source = ScreenCaptureSource(sct, self.capture_backend)
                self.capture_source = capture_source
                frame_count = 0
                warmup_complete = False
                
                while self.is_running.is_set():
                    quiet_threads.checkpoint()
                    try:
                        video = self.video_publisher
                        video_active = video is not None and video.has_subscribers()
                        mjpeg_active = self.shared_buffer.get_client_count() > 0
                        if video is not None and getattr(video, "is_native", False):
                            # The native process captures and encodes by itself; it only
                            # needs the (possibly moving) capture area.
                            try:
                                video.update_area(self._get_current_capture_area(monitors))
                            except Exception:
                                pass
                            if not mjpeg_active:
                                warmup_complete = True
                                quiet_threads.sleep(IDLE_CAPTURE_WAIT_S)
                                continue
                            video_active = False
                        if warmup_complete and not mjpeg_active and not video_active:
                            quiet_threads.sleep(IDLE_CAPTURE_WAIT_S)
                            continue

                        # Get updated capture area (in case it changed)
                        try:
                            capture_area = self._get_current_capture_area(monitors)
                            if self.dynamic_resolution:
                                new_res = self._calculate_stream_resolution(
                                    capture_area['width'],
                                    capture_area['height']
                                )
                                if self.resolution != new_res:
                                    with self.lock:
                                        self.resolution = new_res
                                    _debug_print(f"[DEBUG] Dynamic resolution updated to: {new_res}")
                        except Exception as e:
                            print(f"[ERROR] Failed to get updated capture area: {e}")
                            # Continue with last known area
                        
                        # Waits for the next frame slot (MSS) or the next
                        # compositor frame (DXGI); None means the screen is unchanged.
                        captured = capture_source.next_frame(capture_area, self.frame_time)
                        if captured is None:
                            continue
                        frame, source_colorspace = captured
                        current_time = time.perf_counter()
                        
                        # Crop to the client aspect ratio, but only resize when
                        # reducing pixel count. The WebView handles visual upscale.
                        with self.lock:
                            current_res = self.resolution
                            fit = self.client_fit
                            client_w = self.client_w
                            client_h = self.client_h
                            jpeg_quality = self.quality
                        if video_active:
                            # The native player reports its own view size and fit.
                            geometry = video.client_geometry()
                            if geometry is not None:
                                fit, client_w, client_h = geometry
                            
                        if fit == 'width_fill' and client_w and client_h:
                            h_src, w_src = frame.shape[:2]
                            geometry = _calculate_width_fill_geometry(
                                w_src,
                                h_src,
                                client_w,
                                client_h,
                                self.max_output_long_edge,
                            )
                            if geometry:
                                (
                                    crop_left,
                                    crop_top,
                                    crop_width,
                                    crop_height,
                                    output_width,
                                    output_height,
                                ) = geometry
                                if crop_width != w_src or crop_height != h_src:
                                    frame = frame[
                                        crop_top:crop_top + crop_height,
                                        crop_left:crop_left + crop_width,
                                    ]

                                if (
                                    output_width < frame.shape[1]
                                    or output_height < frame.shape[0]
                                ):
                                    frame = cv.resize(frame, (output_width, output_height))
                        elif current_res and current_res != (capture_area['width'], capture_area['height']):
                            # Fallback to standard resolution resizing
                            frame = cv.resize(frame, current_res)
                        
                        if not frame.flags.c_contiguous:
                            frame = np.ascontiguousarray(frame)

                        if video_active:
                            video.submit_frame(frame, source_colorspace)

                        # Nobody watches MJPEG while the native player is fed: skip the JPEG.
                        if mjpeg_active or not video_active:
                            # simplejpeg is backed by libjpeg-turbo. Accurate integer DCT
                            # keeps quality comparisons consistent and avoids the known
                            # fast-DCT performance penalty at JPEG quality 98-100.
                            jpeg_bytes = encode_jpeg(
                                frame,
                                quality=jpeg_quality,
                                colorspace=source_colorspace,
                                colorsubsampling='420',
                                fastdct=False,
                            )
                            self.shared_buffer.put_frame(jpeg_bytes)
                        warmup_complete = True
                        
                        # Update FPS counter
                        frame_count += 1
                        if current_time - self.last_fps_update >= 1.0:
                            self.fps_counter = frame_count / (current_time - self.last_fps_update)
                            _debug_print(f"[DEBUG] Capture FPS: {self.fps_counter:.2f}")
                            frame_count = 0
                            self.last_fps_update = current_time
                        
                    except Exception as e:
                        print(f"[!] Error in screen capture frame: {e}")
                        quiet_threads.sleep(0.1)
                        
        except Exception as e:
            print(f"[!] Error in screen capture loop: {e}")
            import traceback
            traceback.print_exc()
        finally:
            source = self.capture_source
            self.capture_source = None
            if source is not None:
                source.close()
        
        _debug_print("[DEBUG] Screen capture loop ended")

    def _run_capture_loop(self):
        with quiet_threads.worker():
            self.screen_capture_loop()

    def start(self):
        """Start the server with production or development configuration"""
        try:
            self.is_running.set()
            
            # Start capture thread first
            _debug_print("[DEBUG] Starting capture thread...")
            self.capture_thread = Thread(target=self._run_capture_loop, daemon=True)
            self.capture_thread.start()
            
            # Wait for capture thread to initialize and capture first frame
            _debug_print("[DEBUG] Waiting for first frame...")
            max_wait = 5  # 5 seconds max wait
            wait_count = 0
            while wait_count < max_wait * 10:  # Check every 0.1 seconds
                if self.shared_buffer.get_current_frame() is not None:
                    _debug_print("[DEBUG] First frame captured, ready to serve")
                    break
                quiet_threads.sleep(0.1)
                wait_count += 1
            
            if self.shared_buffer.get_current_frame() is None:
                print("[WARNING] No frame captured after waiting, server may not work properly")
            
            # Start FPS display thread
            if self.show_fps and self.debug_logging:
                self.fps_display_thread = Thread(target=self.fps_display_loop, daemon=True)
                self.fps_display_thread.start()
            
            print(f"Starting screen streaming server on {self.host}:{self.port}")
            print(f"Target FPS: {self.target_fps}, Quality: {self.get_jpeg_quality()}%")
            print(f"Production server: {'Enabled' if self.use_production_server else 'Disabled'}")
            
            if self.use_production_server:
                self._start_production_server()
            else:
                self._start_development_server()
                
        except Exception as e:
            print(f"[!] Error starting screen streaming server: {e}")
            self.is_running.clear()
            raise e
    
    def _start_production_server(self):
        """Start with production server (Waitress for Windows, Gunicorn for Unix)."""
        server_class, server_type = _import_production_server()

        def run_waitress():
            from waitress import serve
            serve(
                self.app,
                host=self.host,
                port=self.port,
                threads=6,
                connection_limit=1000,
                cleanup_interval=30,
                channel_timeout=120,
                log_socket_errors=True,
                send_bytes=65536,
                max_request_header_size=8192,
                max_request_body_size=1048576,
                socket_options=None,
                asyncore_use_poll=True,
                expose_tracebacks=True
            )
        
        if server_class is None:
            print("[!] Production server not available, falling back to development server")
            self._start_development_server()
            return
        
        if server_type == 'waitress':
            # Waitress for Windows
            print("[+] Starting Waitress production server...")
            try:
                run_waitress()
            except Exception as e:
                print(f"[!] Waitress server failed to start: {e}")
                print("[!] Falling back to development server")
                import traceback
                traceback.print_exc()
                self._start_development_server()
        else:
            # Gunicorn for Unix-like systems
            if 'bpy' in sys.modules:
                print("[!] Gunicorn is not compatible with Blender embedded Python, switching to Waitress")
                try:
                    run_waitress()
                    return
                except Exception as e:
                    print(f"[!] Waitress server failed to start: {e}")
                    print("[!] Falling back to development server")
                    import traceback
                    traceback.print_exc()
                    self._start_development_server()
                    return
            if threading.current_thread() is not threading.main_thread():
                print("[!] Gunicorn requires main thread in this environment, switching to Waitress")
                try:
                    run_waitress()
                    return
                except Exception as e:
                    print(f"[!] Waitress server failed to start: {e}")
                    print("[!] Falling back to development server")
                    import traceback
                    traceback.print_exc()
                    self._start_development_server()
                    return
            print("[+] Starting Gunicorn production server...")
            try:
                class StandaloneApplication(server_class):
                    def __init__(self, app, options=None):
                        self.options = options or {}
                        self.application = app
                        super().__init__()
                    
                    def load_config(self):
                        config = {key: value for key, value in self.options.items()
                                 if key in self.cfg.settings and value is not None}
                        for key, value in config.items():
                            self.cfg.set(key.lower(), value)
                    
                    def load(self):
                        return self.application
                
                gevent_available = True
                try:
                    import gevent
                except ImportError:
                    gevent_available = False

                options = {
                    'bind': f'{self.host}:{self.port}',
                    'workers': 1,
                    'worker_class': 'gevent' if gevent_available else 'gthread',
                    'worker_connections': 1000 if gevent_available else None,
                    'threads': 8 if not gevent_available else None,
                    'timeout': 0,
                    'keepalive': 5,
                    'max_requests': 0,
                    'preload_app': True,
                    'access_logfile': '-',
                    'error_logfile': '-',
                    'loglevel': 'warning',
                }
                
                StandaloneApplication(self.app, options).run()
            except Exception as e:
                print(f"[!] Gunicorn server failed to start: {e}")
                print("[!] Falling back to development server")
                import traceback
                traceback.print_exc()
                self._start_development_server()
    
    def _start_development_server(self):
        """Start with Flask's development server"""
        print("[+] Starting Flask development server...")
        self.server = make_server(self.host, self.port, self.app, threaded=True)
        quiet_threads.serve(self.server)

    def _get_current_capture_area(self, monitors):
        """Get current capture area in MSS format, checking for real-time updates"""
        custom_area = self._custom_capture_area
        # Check if we have a custom capture area from real-time updates
        if custom_area:
            capture_area = custom_area
            # Handle both formats: new format uses 'x'/'y', old format uses 'left'/'top'
            if 'x' in capture_area and 'y' in capture_area:
                x, y, w, h = capture_area['x'], capture_area['y'], capture_area['width'], capture_area['height']
                # Convert to MSS format for capture
                return {"left": int(x), "top": int(y), "width": int(w), "height": int(h)}
            else:
                return capture_area
        else:
            # Use legacy method for initial setup
            x, y, w, h = self.get_capture_area(monitors)
            return {"left": int(x), "top": int(y), "width": int(w), "height": int(h)}

    def get_capture_area(self, monitors):
        """Get capture area for specified monitor"""
        if self.monitor_num >= len(monitors):
            print(f"[!] Monitor {self.monitor_num} not found, using monitor 1")
            self.monitor_num = 1
        
        monitor = monitors[self.monitor_num]
        x, y, w, h = monitor.values()
        
        # Check if we have custom crop coordinates (from real-time updates)
        if hasattr(self, 'custom_crop') and self.custom_crop:
            # Use absolute crop coordinates
            crop_x = x + self.custom_crop['x']
            crop_y = y + self.custom_crop['y']
            crop_w = self.custom_crop['width']
            crop_h = self.custom_crop['height']
            
            _debug_print(f"[+] Using custom crop: {crop_w}x{crop_h} at ({self.custom_crop['x']}, {self.custom_crop['y']})")
            return (crop_x, crop_y, crop_w, crop_h)
        
        # If no specific area is requested, use center crop at 60% size for performance
        if self.area is None:
            # Center crop to reduce capture size (adjustable for performance)
            crop_factor = 0.6  # Change this: 0.3=30%, 0.6=60%, 0.7=70%
            crop_w = int(w * crop_factor)
            crop_h = int(h * crop_factor)
            
            # Center the crop area
            crop_x = x + (w - crop_w) // 2
            crop_y = y + (h - crop_h) // 2
            
            _debug_print(f"[+] Using center crop: {crop_w}x{crop_h} from full {w}x{h}")
            return (crop_x, crop_y, crop_w, crop_h)
        
        # Center the requested area within the monitor
        area_w, area_h = self.area
        x = x + max(0, (w - area_w) // 2)
        y = y + max(0, (h - area_h) // 2)
        
        # Ensure area doesn't exceed monitor boundaries
        area_w = min(area_w, w)
        area_h = min(area_h, h)
        
        return (x, y, area_w, area_h)

    def fps_display_loop(self):
        """Display FPS and stats in console"""
        _debug_print("[DEBUG] FPS display loop started!")
        
        if not self.show_fps:
            _debug_print("[DEBUG] show_fps is False, exiting...")
            return
            
        print("\n" + "="*60)
        print("📊 REAL-TIME PERFORMANCE MONITOR")
        print("="*60)
        
        while self.is_running.is_set():
            try:
                # Clear the line and show current stats
                fps_str = f"🚀 Capture FPS: {self.fps_counter:6.2f}"
                mjpeg_fps_str = f"📺 MJPEG FPS: {self.mjpeg_fps_counter:6.2f}"
                clients_str = f"👥 Clients: {self.mjpeg_clients}"
                resolution_str = f"📱 Resolution: {self.resolution[0]}x{self.resolution[1]}" if self.resolution else "📱 Resolution: Unknown"
                queue_str = f" Queue Size: {self.shared_buffer.get_client_count()}"
                status_str = f"🟢 Status: {'Running' if self.is_running.is_set() else 'Stopped'}"
                
                # Create a status line
                status_line = f"{fps_str} | {mjpeg_fps_str} | {clients_str} | {resolution_str} | {queue_str} | {status_str}"
                
                # Clear line and print status (overwrite previous line)
                print(f"\r{status_line}", end="", flush=True)
                
                time.sleep(1)  # Update every second
                
            except Exception as e:
                print(f"\n[!] FPS Display error: {e}")
                break
        
        print("\n📊 Performance monitor stopped.")

    def get_local_ip(self):
        """Get local IP address"""
        try:
            # Connect to a remote address to determine local IP
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.connect(("8.8.8.8", 80))
            local_ip = s.getsockname()[0]
            s.close()
            return local_ip
        except:
            return "localhost"

    def shutdown_server(self):
        """Shutdown the Flask server gracefully (legacy method)"""
        _debug_print("[DEBUG] Legacy shutdown_server called, delegating to stop()")
        return self.stop()

    def get_reconnect_status(self):
        """Get current reconnection status"""
        return {
            'auto_reconnect': self.auto_reconnect,
            'attempts': self.reconnect_attempts,
            'max_attempts': self.max_reconnect_attempts,
            'last_activity': self.last_client_activity,
            'is_running': self.is_running.is_set()
        }

    def update_crop_area(self, crop_data):
        """Update crop area for real-time streaming updates"""
        try:
            # Store the crop data for use in capture loop
            with self.lock:
                self._custom_capture_area = crop_data
                if self.dynamic_resolution and crop_data:
                    self.resolution = self._calculate_stream_resolution(
                        crop_data['width'],
                        crop_data['height']
                    )
            _debug_print(f"[DEBUG] Updated crop area: {crop_data}, resolution: {self.resolution}")
            return True
        except Exception as e:
            print(f"[ERROR] Error updating crop area: {e}")
            return False

    def stop(self):
        """Stop the streaming server and clean up all resources"""
        _debug_print("[DEBUG] Starting streaming server shutdown...")
        
        try:
            # Step 1: Stop the running flag to signal all threads to stop
            if self.is_running.is_set():
                self.is_running.clear()
                _debug_print("[DEBUG] Running flag cleared")
            else:
                _debug_print("[DEBUG] Server was already stopped")
                return True
            
            publisher = self.video_publisher
            self.video_publisher = None
            self.video_config = None
            self._video_generation += 1
            if publisher is not None:
                publisher.stop()

            # Step 2: Wait for and clean up capture thread
            if self.capture_thread and self.capture_thread.is_alive():
                _debug_print("[DEBUG] Waiting for capture thread to stop...")
                self.capture_thread.join(timeout=3.0)
                if self.capture_thread.is_alive():
                    print("[WARNING] Capture thread did not stop within timeout")
                else:
                    _debug_print("[DEBUG] Capture thread stopped successfully")
            
            # Step 3: Wait for and clean up FPS display thread  
            if self.fps_display_thread and self.fps_display_thread.is_alive():
                _debug_print("[DEBUG] Waiting for FPS display thread to stop...")
                self.fps_display_thread.join(timeout=2.0)
                if self.fps_display_thread.is_alive():
                    print("[WARNING] FPS display thread did not stop within timeout")
                else:
                    _debug_print("[DEBUG] FPS display thread stopped successfully")
            
            # Step 4: Shutdown the web server
            _debug_print("[DEBUG] Shutting down web server...")
            if hasattr(self, 'server') and self.server:
                try:
                    self.server.shutdown()
                    _debug_print("[DEBUG] Flask development server shutdown")
                except Exception as e:
                    print(f"[WARNING] Error shutting down Flask server: {e}")
            
            # For waitress/production server, we need to force stop since it doesn't have clean shutdown
            # The server will be terminated when the main thread exits
            
            # Step 5: Reset all state variables to initial values
            self.reset_state()
            
            _debug_print("[DEBUG] ✅ Streaming server stopped and cleaned up successfully")
            return True
            
        except Exception as e:
            print(f"[ERROR] Error during server shutdown: {e}")
            import traceback
            traceback.print_exc()
            return False

    def reset_state(self):
        """Reset all state variables to initial values for clean restart"""
        _debug_print("[DEBUG] Resetting server state...")
        
        try:
            # Reset FPS counters
            self.fps_counter = 0.0
            self.last_fps_update = time.perf_counter()
            self.frame_count = 0
            
            # Reset MJPEG counters
            self.mjpeg_fps_counter = 0.0
            self.mjpeg_frame_count = 0
            self.mjpeg_fps_start_time = time.time()
            self.mjpeg_last_update = time.time()
            self.mjpeg_clients = 0
            self.mjpeg_last_frame_time = time.time()
            self.mjpeg_last_counted_sequence = -1
            
            # Reset reconnect state
            self.reconnect_attempts = 0
            self.last_client_activity = time.time()
            
            # Clear and reset shared buffer
            if hasattr(self, 'shared_buffer') and self.shared_buffer:
                self.shared_buffer.reset()
            
            # Reset thread references
            self.capture_thread = None
            self.fps_display_thread = None
            self.server = None
            self.server_thread = None
            self.production_server = None
            
            # Reset custom capture area
            self._custom_capture_area = None
            
            _debug_print("[DEBUG] ✅ State reset completed")
            
        except Exception as e:
            print(f"[ERROR] Error resetting state: {e}")
            import traceback
            traceback.print_exc()


if __name__ == "__main__":
    import argparse
    
    parser = argparse.ArgumentParser(description="Web Screen Streaming Server")
    parser.add_argument('--host', default='0.0.0.0', help='Host to bind to (default: 0.0.0.0)')
    parser.add_argument('--port', type=int, default=8080, help='Port to listen on (default: 8080)')
    parser.add_argument('--monitor', type=int, default=1, help='Monitor to capture (default: 1, use 0 for all monitors)')
    parser.add_argument('--width', type=int, default=None, help='Capture width (default: full monitor)')
    parser.add_argument('--height', type=int, default=None, help='Capture height (default: full monitor)')
    parser.add_argument(
        '--quality',
        type=int,
        choices=JPEG_QUALITY_VALUES,
        default=JPEG_QUALITY_DEFAULT,
        help=f'JPEG quality for newly encoded frames (default: {JPEG_QUALITY_DEFAULT})',
    )
    parser.add_argument('--no-fps', action='store_true', help='Disable FPS display in console')
    
    args = parser.parse_args()
    
    # Create and start server
    area = None
    if args.width and args.height:
        area = (args.width, args.height)
    
    server = WebScreenStreamer(
        host=args.host,
        port=args.port,
        monitor=args.monitor,
        area=area,
        quality=args.quality,
        show_fps=not args.no_fps  # Enable FPS display by default
    )
    
    server.start()
