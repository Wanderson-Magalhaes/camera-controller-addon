###############################################################################
# Camera Controller - Crop Config Server Module
# SPDX-License-Identifier: GPL-3.0-or-later
###############################################################################
import os
import socket
import threading
import time
import json
import hmac
import secrets
from .utils import debug_print, get_local_ip

# Flask imports will be done conditionally when server is actually needed
Flask = None
request = None
jsonify = None
render_template = None
send_file = None
make_server = None

def _import_flask_dependencies():
    """Import Flask dependencies only when needed"""
    global Flask, request, jsonify, render_template, send_file, make_server
    
    if Flask is None:
        try:
            from flask import Flask as FlaskClass, request as flask_request, jsonify as flask_jsonify, render_template as flask_render_template, send_file as flask_send_file
            from werkzeug.serving import make_server as werkzeug_make_server
            
            Flask = FlaskClass
            request = flask_request
            jsonify = flask_jsonify
            render_template = flask_render_template
            send_file = flask_send_file
            make_server = werkzeug_make_server
            
            return True
        except ImportError as e:
            debug_print(f"Failed to import Flask dependencies: {e}")
            return False
    return True

# Global variables
config_server = None
config_server_thread = None
config_server_running = False
config_server_port = 8081

CROP_ACCESS_COOKIE = "bcc_crop_access"


def send_udp_message(message):
    """Send UDP message to connected Android client"""
    try:
        # Import main module to access UDP socket
        from .module_access import get_main_module
        blender_camera_controller = get_main_module()
        
        if (blender_camera_controller and 
            blender_camera_controller.udp_socket and 
            blender_camera_controller.last_client_addr and 
            blender_camera_controller.server_running):
            
            payload = message.encode("utf-8")
            session = getattr(blender_camera_controller, "control_session", None)
            if session is not None:
                payload = session.wrap(blender_camera_controller.last_client_addr, payload)
            blender_camera_controller.udp_socket.sendto(
                payload,
                blender_camera_controller.last_client_addr
            )
            debug_print(f"Sent UDP message: {message}")
        else:
            debug_print(f"Cannot send UDP message - no client connected: {message}")
    except Exception as e:
        debug_print(f"Error sending UDP message: {e}")



def send_streaming_webview_update():
    """Send update signal to refresh streaming webview on Android client"""
    send_udp_message(json.dumps({"type": "update_streaming_webview"}, separators=(",", ":"), ensure_ascii=False))

def check_port_available(port):
    """Check if a port is available for use"""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(1)
            result = sock.connect_ex(('localhost', port))
            return result != 0  # Port is available if connection fails
    except Exception as e:
        debug_print(f"Error checking port {port}: {e}")
        return False

def find_available_port(start_port=8081, max_attempts=10):
    """Find an available port starting from start_port"""
    for i in range(max_attempts):
        port = start_port + i
        if check_port_available(port):
            return port
    return None

class CropConfigServer:
    """Flask server for crop configuration and streaming interface"""
    
    def __init__(self, port=8081):
        # Import Flask dependencies before initializing
        if not _import_flask_dependencies():
            raise ImportError("Flask dependencies are not available")
        
        # Get the directory where this file is located
        addon_dir = os.path.dirname(os.path.abspath(__file__))
        templates_dir = os.path.join(addon_dir, 'templates')
        
        self.app = Flask(__name__, template_folder=templates_dir)
        from .quiet_threads import guard_wsgi
        self.app.wsgi_app = guard_wsgi(self.app.wsgi_app)
        self.port = port
        
        # Every route needs this server's random access token: the page Blender opens carries it
        # as ?t=, later requests from that page send the cookie set below. Without it nobody on the
        # network (and no other website) can capture the screen or start, stop or crop streaming.
        # No CORS headers: only the page this server serves may call it.
        self.access_token = secrets.token_urlsafe(24)

        @self.app.before_request
        def require_access_token():
            if request.path == '/favicon.ico':
                return None
            supplied = request.args.get('t') or request.cookies.get(CROP_ACCESS_COOKIE) or ''
            if not hmac.compare_digest(supplied, self.access_token):
                return ("Forbidden: open Crop Configuration from Blender.", 403, {'Content-Type': 'text/plain'})
            request.environ['bcc_token_in_query'] = bool(request.args.get('t'))
            return None

        @self.app.after_request
        def after_request(response):
            if request.environ.get('bcc_token_in_query'):
                response.set_cookie(CROP_ACCESS_COOKIE, self.access_token, httponly=True, samesite='Strict')
            return response
        self.running = False
        self.streaming_active = False
        self.current_crop = {"x": 0, "y": 0, "width": 800, "height": 600}
        self.monitor_info = None
        self.screenshot_path = None
        
        # Callback functions for real-time updates
        self.on_crop_update_callback = None
        
        # Set up routes
        self._setup_routes()
        
    
    def _setup_routes(self):
        """Set up Flask routes"""
        
        @self.app.route('/')
        def index():
            return self._render_crop_interface()
        
        @self.app.route('/settings')
        def settings():
            return self._render_crop_interface()
        
        @self.app.route('/favicon.ico')
        def favicon():
            return send_file(os.path.join(self.app.template_folder, 'favicon.ico'), mimetype='image/x-icon')
        
        @self.app.route('/screenshot')
        def get_screenshot():
            """Serve the current screenshot"""
            if self.screenshot_path and os.path.exists(self.screenshot_path):
                return send_file(self.screenshot_path, mimetype='image/png')
            else:
                # Return a placeholder image or error
                return jsonify({"error": "No screenshot available"}), 404
        
        @self.app.route('/screenshot-info')
        def get_screenshot_info():
            """Get screenshot information including last modified time"""
            if self.screenshot_path and os.path.exists(self.screenshot_path):
                try:
                    stat = os.stat(self.screenshot_path)
                    return jsonify({
                        "path": self.screenshot_path,
                        "last_modified": stat.st_mtime,
                        "size": stat.st_size
                    })
                except Exception as e:
                    return jsonify({"error": str(e)}), 500
            else:
                return jsonify({"error": "No screenshot available"}), 404

        @self.app.route('/update-screenshot', methods=['POST'])
        def update_screenshot():
            """Trigger a new screenshot capture"""
            try:
                import bpy
                scene = bpy.context.scene
                selected_monitor_id = getattr(scene, 'streaming_selected_monitor', 0)
                
                if selected_monitor_id <= 0:
                    return jsonify({"error": "No monitor selected"}), 400
                
                # Import and use the monitor setup function
                from .monitor_setup import capture_monitor_screenshot
                screenshot_path = capture_monitor_screenshot(selected_monitor_id)
                
                if screenshot_path:
                    # Update the server's screenshot
                    self.set_screenshot(screenshot_path)
                    debug_print(f"Screenshot updated via web interface: {screenshot_path}")
                    
                    return jsonify({
                        "success": True,
                        "message": "Screenshot updated successfully",
                        "screenshot_path": screenshot_path
                    })
                else:
                    return jsonify({"error": "Failed to capture screenshot"}), 500
                    
            except Exception as e:
                debug_print(f"Error updating screenshot via web interface: {e}")
                return jsonify({"error": str(e)}), 500
        
        @self.app.route('/crop-data', methods=['GET'])
        def get_crop_data():
            """Get current crop data - enhanced for dev mode support"""
            return jsonify({
                "success": True,
                "crop_data": self.current_crop,
                "monitor_info": self.monitor_info
            })
        
        @self.app.route('/apply-crop', methods=['POST'])
        def apply_crop():
            """Apply crop area settings with full streaming restart if needed"""
            try:
                data = request.get_json()
                if not data:
                    return jsonify({"error": "No data provided"}), 400
                
                # Validate crop data
                required_fields = ['x', 'y', 'width', 'height']
                for field in required_fields:
                    if field not in data:
                        return jsonify({"error": f"Missing field: {field}"}), 400
                
                # Update current crop data
                new_crop = {
                    "x": int(data['x']),
                    "y": int(data['y']),
                    "width": int(data['width']),
                    "height": int(data['height'])
                }
                
                # Update using the update_crop_data method to trigger callbacks
                self.update_crop_data(new_crop)
                
                # Apply to Blender scene
                self._apply_to_blender_scene()
                
                # Trigger UI refresh in Blender
                self._trigger_ui_refresh()
                
                # If streaming is running, restart it with new crop settings
                from .streaming_manager import is_streaming_running, stop_streaming, start_streaming
                
                was_streaming = is_streaming_running()
                streaming_url = None
                
                if was_streaming:
                    debug_print("Stopping streaming to apply new crop settings...")
                    stop_streaming()
                    
                    # Wait a moment for clean shutdown
                    import time
                    time.sleep(1)
                    
                    debug_print("Restarting streaming with new crop settings...")
                    start_streaming()
                    
                    # Get streaming URL
                    try:
                        import bpy
                        streaming_port = getattr(bpy.context.scene, 'streaming_port', 8080)
                        from .utils import get_local_ip
                        server_ip = get_local_ip()
                        streaming_url = f"http://{server_ip}:{streaming_port}"
                    except:
                        pass
                    
                    debug_print("Streaming restarted with new crop area")
                
                debug_print(f"Applied crop: {self.current_crop}")
                
                # Send UDP message to Android client to update streaming webview
                # This will tell the Android app to refresh the streaming webview with new crop settings
                send_streaming_webview_update()
                
                return jsonify({
                    "success": True, 
                    "crop": self.current_crop,
                    "streaming_restarted": was_streaming,
                    "streaming_url": streaming_url,
                    "refresh_browser": True  # Signal to refresh the streaming page
                })
                
            except Exception as e:
                debug_print(f"Error applying crop: {e}")
                return jsonify({"error": str(e)}), 500
        
        @self.app.route('/streaming-status', methods=['GET'])
        def get_streaming_status():
            """Get current streaming status"""
            # Check actual streaming status from streaming manager
            try:
                from .streaming_manager import is_streaming_running
                actual_streaming = is_streaming_running()
                # Sync our internal state with actual state
                self.streaming_active = actual_streaming
            except:
                pass
                
            return jsonify({
                "streaming": self.streaming_active,
                "crop_configured": self.current_crop['width'] > 0 and self.current_crop['height'] > 0
            })
        
        @self.app.route('/start-streaming', methods=['POST'])
        def start_streaming():
            """Start streaming with current crop settings"""
            try:
                if self.current_crop['width'] <= 0 or self.current_crop['height'] <= 0:
                    return jsonify({"error": "Crop area not configured"}), 400
                
                # Apply crop settings first
                self._apply_to_blender_scene()
                
                # Start streaming via Blender operator
                self._start_blender_streaming()
                
                self.streaming_active = True
                
                # Trigger UI refresh in Blender
                self._trigger_ui_refresh()
                
                # Get streaming URL
                try:
                    import bpy
                    streaming_port = getattr(bpy.context.scene, 'streaming_port', 8080)
                except:
                    streaming_port = 8080
                    
                server_ip = get_local_ip()
                streaming_url = f"http://{server_ip}:{streaming_port}"
                
                debug_print("Streaming started via web interface")
                return jsonify({
                    "success": True, 
                    "streaming": True,
                    "url": streaming_url
                })
                
            except Exception as e:
                debug_print(f"Error starting streaming: {e}")
                return jsonify({"error": str(e)}), 500
        
        @self.app.route('/stop-streaming', methods=['POST'])
        def stop_streaming():
            """Stop streaming"""
            try:
                # Stop streaming via Blender operator
                self._stop_blender_streaming()
                
                self.streaming_active = False
                
                # Trigger UI refresh in Blender
                self._trigger_ui_refresh()
                debug_print("Streaming stopped via web interface")
                return jsonify({"success": True, "streaming": False})
                
            except Exception as e:
                debug_print(f"Error stopping streaming: {e}")
                return jsonify({"error": str(e)}), 500
        

    
    def _apply_to_blender_scene(self):
        """Apply crop settings to Blender scene properties"""
        try:
            import bpy
            scene = bpy.context.scene
            scene.streaming_crop_x = self.current_crop['x']
            scene.streaming_crop_y = self.current_crop['y']
            scene.streaming_crop_width = self.current_crop['width']
            scene.streaming_crop_height = self.current_crop['height']
            debug_print("Applied crop settings to Blender scene")
        except Exception as e:
            debug_print(f"Error applying crop to Blender scene: {e}")
    
    def _trigger_ui_refresh(self):
        """Trigger UI refresh in Blender to update panels"""
        try:
            import bpy
            
            def refresh_ui():
                # Force refresh of all areas
                for window in bpy.context.window_manager.windows:
                    for area in window.screen.areas:
                        area.tag_redraw()
                debug_print("UI refreshed after crop settings update")
            
            # Ensure this runs on the main thread
            bpy.app.timers.register(lambda: refresh_ui() or None, first_interval=0.0)
        except Exception as e:
            debug_print(f"Error triggering UI refresh: {e}")
    
    def _start_blender_streaming(self):
        """Start streaming via Blender operators"""
        try:
            # Check if streaming is already running
            from .streaming_manager import get_streaming_status, start_streaming
            streaming_status = get_streaming_status()
            
            if not streaming_status['running']:
                # Start streaming using the function instead of operator
                success = start_streaming()
                if success:
                    debug_print("Started Blender streaming via web interface")
                else:
                    debug_print("Failed to start Blender streaming")
            else:
                debug_print("Blender streaming already running")
                
        except Exception as e:
            debug_print(f"Error starting Blender streaming: {e}")
    
    def _stop_blender_streaming(self):
        """Stop streaming via Blender operators"""
        try:
            # Check if streaming is running and stop it
            from .streaming_manager import get_streaming_status, cleanup_streaming
            streaming_status = get_streaming_status()
            
            if streaming_status['running']:
                # Stop streaming using the function instead of operator
                cleanup_streaming()
                debug_print("Stopped Blender streaming via web interface")
            else:
                debug_print("Blender streaming not running")
                
        except Exception as e:
            debug_print(f"Error stopping Blender streaming: {e}")
    
    def _render_crop_interface(self):
        """Render the crop configuration interface"""
        return render_template('crop_config.html', 
                                crop_data=self.current_crop,
                                monitor_info=self.monitor_info)
    
    def set_screenshot(self, screenshot_path):
        """Set the screenshot path for the interface"""
        self.screenshot_path = screenshot_path
        debug_print(f"Set screenshot path: {screenshot_path}")
    
    def set_monitor_info(self, monitor_info):
        """Set monitor information"""
        self.monitor_info = monitor_info
        debug_print(f"Set monitor info: {monitor_info}")
    
    def update_crop_data(self, crop_data):
        """Update current crop data"""
        self.current_crop.update(crop_data)
        debug_print(f"Updated crop data: {self.current_crop}")
        
        # Trigger callbacks for real-time updates
        if self.on_crop_update_callback:
            try:
                self.on_crop_update_callback(self.current_crop)
            except Exception as e:
                debug_print(f"Error in crop update callback: {e}")
    
    def set_crop_update_callback(self, callback):
        """Set callback function to be called when crop data changes"""
        self.on_crop_update_callback = callback
        debug_print("Set crop update callback")
    
    def update_streaming_status(self, status_data):
        """Update streaming status from external source (like streaming manager)"""
        self.streaming_active = status_data.get('running', False)
        event_type = status_data.get('event', 'status_change')
        debug_print(f"Config server streaming status updated: running={self.streaming_active}, event={event_type}")

    def start(self):
        """Start the Flask server"""
        try:
            self.running = True
            debug_print(f"Starting crop configuration server on port {self.port}")
            
            # Create server using werkzeug make_server for proper shutdown capability
            self.server = make_server('0.0.0.0', self.port, self.app, threaded=True)
            from . import quiet_threads
            quiet_threads.serve(self.server)
            
        except Exception as e:
            debug_print(f"Error starting crop configuration server: {e}")
            self.running = False
            raise e
    
    def stop(self):
        """Stop the Flask server"""
        self.running = False
        
        # Properly shutdown the Flask server
        if hasattr(self, 'server') and self.server:
            try:
                self.server.shutdown()
                debug_print("Flask server shutdown requested")
            except Exception as e:
                debug_print(f"Error shutting down Flask server: {e}")
        
        debug_print("Stopped crop configuration server")

# HTML Template with One Dark Pro theme


def are_flask_dependencies_available():
    """Check if Flask dependencies are available"""
    try:
        import flask
        import werkzeug
        return True
    except ImportError:
        return False

def start_config_server(port=None, monitor_info=None, screenshot_path=None):
    """Start the crop configuration server"""
    global config_server, config_server_thread, config_server_running, config_server_port
    
    if config_server_running:
        debug_print("Config server already running")
        return True, config_server_port
    
    # Check if Flask dependencies are available
    if not are_flask_dependencies_available():
        debug_print("Flask dependencies are not available. Cannot start config server.")
        return False, None
    
    try:
        # Find available port
        if port is None:
            port = find_available_port(8081)
            if port is None:
                debug_print("No available ports found for config server")
                return False, None
        
        if not check_port_available(port):
            debug_print(f"Port {port} is not available for config server")
            return False, None
        
        config_server_port = port
        
        # Create server instance
        config_server = CropConfigServer(port)
        
        # Set initial data
        if monitor_info:
            config_server.set_monitor_info(monitor_info)
        
        if screenshot_path:
            config_server.set_screenshot(screenshot_path)
        
        # Set up real-time update callbacks
        def combined_crop_callback(crop_data):
            """Combined callback that updates both Blender and streaming"""
            # Update Blender properties
            update_blender_properties(crop_data)
            # Update streaming if running
            update_streaming_crop(crop_data)
        
        config_server.set_crop_update_callback(combined_crop_callback)
        
        # Set up streaming state callback from streaming manager to config server
        try:
            from .streaming_manager import add_streaming_state_callback
            add_streaming_state_callback(update_config_server_streaming_status)
        except ImportError:
            debug_print("Could not set up streaming state callback")
        
        # Start server in background thread
        config_server_thread = threading.Thread(
            target=config_server.start,
            daemon=True
        )
        config_server_thread.start()
        
        # Wait a moment to ensure server starts
        time.sleep(0.5)
        
        config_server_running = True
        debug_print(f"Config server started on port {port}")
        
        # Update configuration server status in main server module
        from .server import set_config_server_status
        server_ip = get_local_ip()
        config_url = f"http://{server_ip}:{port}"
        set_config_server_status(True, config_url)
        
        return True, port
        
    except Exception as e:
        debug_print(f"Error starting config server: {e}")
        config_server_running = False
        return False, None

def stop_config_server(stop_blender_streaming=True):
    """Stop the crop configuration server.

    Args:
        stop_blender_streaming: When True, also stop streaming triggered from the config server.
    """
    global config_server, config_server_thread, config_server_running
    
    if not config_server_running:
        return True
    
    try:
        config_server_running = False
        
        if config_server:
            # Optionally stop streaming triggered by the manual crop workflow.
            if stop_blender_streaming:
                try:
                    config_server._stop_blender_streaming()
                except Exception:
                    pass
            config_server.stop()
        
        config_server = None
        config_server_thread = None
        
        debug_print("Config server stopped")
        
        # Update configuration server status in main server module
        from .server import set_config_server_status
        set_config_server_status(False)
        
        return True
        
    except Exception as e:
        debug_print(f"Error stopping config server: {e}")
        return False

def reset_streaming_properties():
    """Reset all streaming-related properties to defaults"""
    try:
        import bpy
        scene = bpy.context.scene
        
        # Reset crop properties
        scene.streaming_crop_x = 0
        scene.streaming_crop_y = 0
        scene.streaming_crop_width = 0
        scene.streaming_crop_height = 0
        scene.streaming_setup_complete = False
        scene.streaming_selected_monitor = 0
        
        debug_print("Reset streaming properties to defaults")
        return True
        
    except Exception as e:
        debug_print(f"Error resetting streaming properties: {e}")
        return False

def cleanup_all_servers():
    """Stop all servers and reset properties"""
    try:
        # Stop config server
        stop_config_server()
        
        # Stop streaming server
        from .streaming_manager import cleanup_streaming
        cleanup_streaming()
        
        # Reset properties
        reset_streaming_properties()
        
        debug_print("All servers stopped and properties reset")
        return True
        
    except Exception as e:
        debug_print(f"Error during cleanup: {e}")
        return False

def update_config_server_crop(crop_data):
    """Update crop data in the running config server"""
    global config_server
    
    if config_server and config_server_running:
        config_server.update_crop_data(crop_data)
        return True
    return False

def update_config_server_screenshot(screenshot_path):
    """Update screenshot in the running config server"""
    global config_server
    
    if config_server and config_server_running:
        config_server.set_screenshot(screenshot_path)
        return True
    return False

def update_blender_properties(crop_data):
    """Update Blender scene properties when crop changes in web interface"""
    try:
        import bpy
        
        def update_props():
            scene = bpy.context.scene
            scene.streaming_crop_x = crop_data['x']
            scene.streaming_crop_y = crop_data['y'] 
            scene.streaming_crop_width = crop_data['width']
            scene.streaming_crop_height = crop_data['height']
            debug_print(f"Updated Blender properties: {crop_data}")
            
            # Force UI refresh to show changes immediately
            for window in bpy.context.window_manager.windows:
                for area in window.screen.areas:
                    if area.type == 'PROPERTIES':
                        area.tag_redraw()
                        break
        
        # Ensure this runs on the main thread
        bpy.app.timers.register(lambda: update_props() or None, first_interval=0.0)
        return True
        
    except Exception as e:
        debug_print(f"Error updating Blender properties: {e}")
        return False

def update_streaming_crop(crop_data):
    """Update streaming server with new crop data"""
    try:
        from .streaming_manager import update_streaming_crop_area
        return update_streaming_crop_area(crop_data)
    except Exception as e:
        debug_print(f"Error updating streaming crop: {e}")
        return False

def update_config_server_streaming_status(status_data):
    """Update config server streaming status from streaming manager"""
    global config_server
    
    if config_server and config_server_running:
        config_server.update_streaming_status(status_data)
        return True
    return False

def get_config_server_status():
    """Get current config server status"""
    return {
        'running': config_server_running,
        'port': config_server_port if config_server_running else None,
        'url': f"http://localhost:{config_server_port}" if config_server_running else None,
        'has_callbacks': config_server.on_crop_update_callback is not None if config_server else False,
        # Query string to open the page with (the server refuses requests without the token).
        'access_query': f"?t={config_server.access_token}" if config_server_running and config_server else "",
    }
