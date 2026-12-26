###############################################################################
# Camera Controller - Dependency Manager Module
# SPDX-License-Identifier: GPL-3.0-or-later
###############################################################################
import os
import shutil
import sys
import importlib
import importlib.machinery
import subprocess
import platform
import time
import bpy
import re

# Compiled module each package cannot work without.
_REQUIRED_NATIVE = {"PIL": "_imaging", "cv2": "cv2", "simplejpeg": "_jpeg", "greenlet": "_greenlet"}
_TAGGED_NATIVE = re.compile(r"(?P<stem>.+?)\.(?:cp|cpython-)\d+[^.]*\.(?:pyd|so)")


def package_problem(path):
    """Why the package folder at ``path`` cannot work in this Python, or None if it looks fine.

    An existing folder is not enough. "Copy Previous Settings" brings the folder from a Blender
    with another Python version, whose compiled files (.cp311) this one cannot load, and an
    interrupted installation leaves a folder with files missing. Nothing is imported here: an
    imported package could not be replaced on Windows.
    """
    if not os.path.isdir(path):
        return "folder not found"
    if not os.path.isfile(os.path.join(path, "__init__.py")):
        return "incomplete installation"
    loadable, tagged = set(), set()
    for root, _dirs, files in os.walk(path):
        for name in files:
            relative = os.path.relpath(os.path.join(root, name), path)
            suffix = next((s for s in importlib.machinery.EXTENSION_SUFFIXES if name.endswith(s)), None)
            match = _TAGGED_NATIVE.fullmatch(name)
            stem = match["stem"] if match else name[:-len(suffix)] if suffix else None
            if stem is None:
                continue
            stem = os.path.join(os.path.dirname(relative), stem)
            if match:
                tagged.add(stem)
            # The bare ".pyd"/".so" suffix also matches files tagged for another Python.
            if suffix and (not match or name == os.path.basename(stem) + suffix):
                loadable.add(stem)
    if tagged - loadable:
        return "installed for another Python version"
    required = _REQUIRED_NATIVE.get(os.path.basename(path))
    if required and required not in loadable:
        return "incomplete installation"
    return None


class DependencyManager:
    """
    A class to manage dependencies for Blender addons.
    Checks for and installs missing Python modules into the Blender modules directory.
    """
    
    def __init__(self, dependencies=None, prefer_extension_storage=True):
        """
        Initialize the dependency manager.
        
        Args:
            dependencies: A list of module names to check and install if needed.
        """
        self.dependencies = dependencies or []
        self.missing_modules = []
        self.installation_errors = {}
        self.prefer_extension_storage = bool(prefer_extension_storage)
        
        # Get paths for installation
        self.addon_directory = os.path.dirname(os.path.realpath(__file__))
        self._supports_extensions = hasattr(bpy.utils, "extension_path_user") and bpy.app.version >= (4, 2, 0)
        self.extension_user_directory = self._get_extension_user_directory(create=False)
        self.module_directory = self._get_extension_modules_directory(create=False)
        if not self.module_directory and not (self._supports_extensions and self.prefer_extension_storage):
            self.module_directory = os.path.join(self.addon_directory, "modules")
        
        # Get Blender's Python executable
        self.python_executable = sys.executable
        self._is_macos = platform.system() == 'Darwin'
        
        # Debug information
        print(f"Python executable: {self.python_executable}")
        if self.extension_user_directory:
            print(f"Extension user path: {self.extension_user_directory}")
        print(f"Module directory: {self.module_directory}")
        print(f"Addon directory: {self.addon_directory}")

        if self.module_directory:
            self._sync_module_directory_into_sys_path()

    def _update_installation_detail(self, message):
        if not message:
            return
        print(message)
        try:
            from .module_access import get_main_module
            main = get_main_module()
            if main is not None:
                main.dependency_installation_detail = message
        except Exception:
            pass

    def _sync_module_directory_into_sys_path(self):
        if not self.module_directory:
            return
        try:
            while self.module_directory in sys.path:
                sys.path.remove(self.module_directory)
            sys.path.insert(0, self.module_directory)
            print(f"Prioritized module directory in sys.path: {self.module_directory}")
        except Exception as e:
            print(f"Error prioritizing module directory in sys.path: {e}")

    def _get_extension_user_directory(self, create=False):
        if not (self._supports_extensions and self.prefer_extension_storage):
            return None
        try:
            return bpy.utils.extension_path_user(__package__, path="", create=bool(create))
        except Exception:
            return None

    def _get_extension_modules_directory(self, create=False):
        if not (self._supports_extensions and self.prefer_extension_storage):
            return None
        try:
            return bpy.utils.extension_path_user(__package__, path="modules", create=bool(create))
        except Exception:
            return None

    def _ensure_pip_available(self):
        try:
            import pip
            return True
        except Exception:
            pass

        try:
            result = subprocess.run(
                [self.python_executable, "-m", "ensurepip", "--upgrade"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                check=False,
            )
            if result.returncode == 0:
                return True
            self.installation_errors["pip"] = (result.stderr or result.stdout or "").strip()
            return False
        except Exception as e:
            self.installation_errors["pip"] = str(e)
            return False

    def _base_requirement_name(self, requirement):
        if not isinstance(requirement, str):
            return ""
        req = requirement.strip()
        if not req:
            return ""
        req = req.split("[", 1)[0]
        match = re.split(r"(==|>=|<=|~=|!=|>|<)", req, maxsplit=1)
        name = (match[0] if match else req).strip().lower()
        return name.replace("_", "-")

    def _has_version_specifier(self, requirement):
        if not isinstance(requirement, str):
            return False
        req = requirement.strip()
        return any(op in req for op in ("==", ">=", "<=", "~=", "!=", ">", "<"))

    def _should_skip_dependency(self, requirement):
        if not self._is_macos:
            return False
        base = self._base_requirement_name(requirement)
        return base in {"gevent", "greenlet", "gunicorn", "packaging"}

    def _resolve_macos_requirement(self, requirement):
        if not self._is_macos:
            return requirement
        if not isinstance(requirement, str):
            return requirement

        normalized = requirement.strip()
        base = self._base_requirement_name(normalized)
        if self._has_version_specifier(normalized):
            return normalized

        py_version = (sys.version_info.major, sys.version_info.minor)
        if base in {"opencv-python", "opencv-python-headless"}:
            version = "4.11.0.86" if py_version >= (3, 13) else "4.10.0.84"
            return f"{base}=={version}"
        if base == "simplejpeg":
            return "simplejpeg==1.9.0"
        if base == "numpy":
            version = "2.3.2" if py_version >= (3, 13) else "1.26.4"
            return f"numpy=={version}"
        if base == "waitress":
            return "waitress==3.0.2"

        return normalized

    def _run_pip_command(self, cmd, timeout_seconds=None):
        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
            )
        except Exception as e:
            return False, str(e)

        start_time = time.time()
        output_lines = []

        try:
            if proc.stdout is None:
                returncode = proc.wait(timeout=timeout_seconds)
                return (returncode == 0), ""

            if platform.system() == "Windows":
                stdout, _ = proc.communicate(timeout=timeout_seconds)
                stdout = stdout or ""
                for line in stdout.splitlines():
                    if line:
                        print(line)
                return (proc.returncode == 0), stdout[-20000:]

            import selectors

            sel = selectors.DefaultSelector()
            sel.register(proc.stdout, selectors.EVENT_READ)

            while True:
                if timeout_seconds is not None and (time.time() - start_time) > timeout_seconds:
                    proc.terminate()
                    try:
                        proc.wait(timeout=5)
                    except Exception:
                        proc.kill()
                    return False, "pip install timed out"

                if proc.poll() is not None:
                    break

                events = sel.select(timeout=0.2)
                if not events:
                    continue

                line = proc.stdout.readline()
                if not line:
                    continue
                line = line.rstrip("\n")
                if line:
                    print(line)
                    output_lines.append(line)

            try:
                sel.unregister(proc.stdout)
            except Exception:
                pass
            try:
                sel.close()
            except Exception:
                pass

            while True:
                line = proc.stdout.readline()
                if not line:
                    break
                line = line.rstrip("\n")
                if line:
                    print(line)
                    output_lines.append(line)
                    if "Building wheel for" in line or "Installing build dependencies" in line:
                        self._update_installation_detail("Compiling local dependencies. This may take a few minutes on macOS.")
                    elif line.startswith("Collecting "):
                        self._update_installation_detail(f"Downloading dependencies: {line.replace('Collecting ', '').strip()}")
                    elif line.startswith("Installing collected packages:"):
                        self._update_installation_detail("Installing downloaded packages. Blender may appear busy for a moment.")

            if proc.returncode == 0:
                return True, "\n".join(output_lines)
            return False, "\n".join(output_lines[-200:])
        except Exception as e:
            try:
                proc.kill()
            except Exception:
                pass
            return False, str(e)
    
    def _create_module_directory(self):
        """Create the Blender modules directory if it doesn't exist."""
        if not self.module_directory and self._supports_extensions and self.prefer_extension_storage:
            self.extension_user_directory = self._get_extension_user_directory(create=True)
            self.module_directory = self._get_extension_modules_directory(create=True)

        if not self.module_directory and not (self._supports_extensions and self.prefer_extension_storage):
            self.module_directory = os.path.join(self.addon_directory, "modules")

        if not self.module_directory:
            return False

        if not os.path.exists(self.module_directory):
            try:
                os.makedirs(self.module_directory, exist_ok=True)
                print(f"Created modules directory: {self.module_directory}")
                self._sync_module_directory_into_sys_path()
                return True
            except Exception as e:
                print(f"Error creating modules directory: {str(e)}")
                return False
        self._sync_module_directory_into_sys_path()
        return True
    
    def _is_module_installed(self, module_info):
        """
        Check if a module is installed, complete and made for this Python version.
        
        Args:
            module_info: List [pip_install_name, expected_folder_name] or string (legacy support)
            
        Returns:
            bool: True if the module can be used, False if it must be installed (again).
        """
        try:
            # Handle both new format [install_name, folder_name_or_list] and legacy string format
            if isinstance(module_info, list) and len(module_info) == 2:
                install_name, folder_info = module_info
                if self._should_skip_dependency(install_name):
                    return True
                
                # Handle multiple folders for a single install in one entry
                if isinstance(folder_info, list):
                    folder_names = folder_info
                    print(f"Checking for module: '{install_name}' -> folders: {folder_names}")
                    
                    # Check that ALL required folders exist
                    all_found = True
                    for folder_name in folder_names:
                        module_path = os.path.join(self.module_directory, folder_name)
                        problem = package_problem(module_path)
                        
                        if problem is None:
                            print(f"  + Found folder: {module_path}")
                        else:
                            print(f"  - {module_path}: {problem}")
                            all_found = False
                    
                    if not all_found:
                        # Debug: List what's actually in the modules directory
                        try:
                            if os.path.exists(self.module_directory):
                                contents = os.listdir(self.module_directory)
                                print(f"Modules directory contents: {contents}")
                            else:
                                print(f"Modules directory does not exist: {self.module_directory}")
                        except Exception as e:
                            print(f"Error listing modules directory: {e}")
                    
                    return all_found
                    
                else:
                    # Single folder case
                    folder_name = folder_info
            else:
                # Legacy support - treat as string
                install_name = module_info
                if self._should_skip_dependency(install_name):
                    return True
                folder_name = module_info.split('[')[0].strip()  # Remove [extra] if present
            
            print(f"Checking for module: '{install_name}' -> folder: '{folder_name}'")
            
            # Check if the folder exists in the modules directory
            module_path = os.path.join(self.module_directory, folder_name)
            exists = os.path.exists(module_path)
            
            if exists:
                problem = package_problem(module_path)
                print(f"Found module folder: {module_path} ({problem or 'ok'})")
                return problem is None
            else:
                print(f"Module folder not found: {module_path}")
                
                # Debug: List what's actually in the modules directory
                try:
                    if os.path.exists(self.module_directory):
                        contents = os.listdir(self.module_directory)
                        print(f"Modules directory contents: {contents}")
                    else:
                        print(f"Modules directory does not exist: {self.module_directory}")
                except Exception as e:
                    print(f"Error listing modules directory: {e}")
                
                return False
            
        except Exception as e:
            print(f"Error checking if module {module_info} is installed: {str(e)}")
            return False
    
    def _install_module(self, module_name):
        """
        Install a Python module into the Blender modules directory and addon directory.
        
        Args:
            module_name: The name of the module to install.
            
        Returns:
            bool: True if installation was successful, False otherwise.
        """
        # Ensure the modules directory exists
        if not self._create_module_directory():
            self.installation_errors[module_name] = "Failed to create modules directory"
            return False
        
        # Install the module using pip
        try:
            # Install to the user modules directory (primary location)
            print(f"Installing {module_name} to {self.module_directory}...")
            self._update_installation_detail(f"Preparing installation of {module_name}...")

            if self._should_skip_dependency(module_name):
                print(f"Skipping optional module on macOS: {module_name}")
                return True

            if not self._ensure_pip_available():
                self.installation_errors[module_name] = self.installation_errors.get("pip", "pip is not available in this Blender Python environment")
                return False

            resolved_module_name = self._resolve_macos_requirement(module_name)
            base_name = self._base_requirement_name(resolved_module_name)
            self._sync_module_directory_into_sys_path()

            if self._is_macos and base_name in {"opencv-python", "opencv-python-headless"}:
                try:
                    import numpy
                except Exception:
                    numpy_req = self._resolve_macos_requirement("numpy")
                    self._update_installation_detail("OpenCV needs NumPy before activation. Downloading a compatible macOS binary wheel...")
                    print(f"Installing {numpy_req} (required by OpenCV on macOS)...")
                    cmd_numpy = [
                        self.python_executable,
                        "-m", "pip",
                        "install",
                        numpy_req,
                        "--target", self.module_directory,
                        "--upgrade",
                        "--only-binary=:all:",
                        "--prefer-binary",
                        "--disable-pip-version-check",
                        "--no-input",
                        "--progress-bar", "off",
                        "--retries", "2",
                        "--default-timeout", "60",
                    ]
                    ok, output = self._run_pip_command(cmd_numpy, timeout_seconds=900)
                    if not ok:
                        self.installation_errors["numpy"] = output or "Failed to install numpy"
                        return False
            
            # simplejpeg ships libjpeg-turbo in platform wheels. Never attempt a
            # source build inside Blender because it would require a native toolchain.
            if base_name == 'simplejpeg':
                self._update_installation_detail("Downloading the libjpeg-turbo JPEG encoder...")
                cmd_modules = [
                    self.python_executable,
                    "-m", "pip",
                    "install",
                    resolved_module_name,
                    "--target",
                    self.module_directory,
                    "--upgrade",
                    "--no-deps",
                    "--only-binary=:all:",
                    "--prefer-binary",
                ]
                print("Using a precompiled simplejpeg/libjpeg-turbo wheel")
            # Special handling for opencv-python - try default first, fallback on macOS if needed
            elif 'opencv-python' in str(resolved_module_name).lower():
                self._update_installation_detail("Downloading the OpenCV binary for macOS. This step may take the longest.")
                # Use default installation method first
                cmd_modules = [
                    self.python_executable, 
                    "-m", "pip", 
                    "install", 
                    resolved_module_name, 
                    "--target", 
                    self.module_directory,
                    "--upgrade",
                    "--no-deps"   # Don't install dependencies to avoid conflicts
                ]
                if self._is_macos:
                    cmd_modules.append("--only-binary=:all:")
                print(f"Using installation for opencv-python (fallback to pre-compiled wheels on macOS if needed)")
            else:
                self._update_installation_detail(f"Downloading package {resolved_module_name}...")
                cmd_modules = [
                    self.python_executable, 
                    "-m", "pip", 
                    "install", 
                    resolved_module_name, 
                    "--target", 
                    self.module_directory,
                    "--upgrade",  # Ensure we get the latest version
                    "--no-deps"   # Don't install dependencies to avoid conflicts
                ]

            if self._is_macos:
                cmd_modules.extend([
                    "--only-binary=:all:",
                    "--prefer-binary",
                ])

            cmd_modules.extend([
                "--disable-pip-version-check",
                "--no-input",
                "--progress-bar", "off",
                "--retries", "2",
                "--default-timeout", "60",
            ])
            
            # Debug: Show the exact command being executed
            print(f"Executing command: {' '.join(cmd_modules)}")
            print(f"Module name argument: '{resolved_module_name}' (type: {type(resolved_module_name)})")
            print(f"Full command list: {cmd_modules}")
            
            # Execute the command with timeout handling for opencv-python on macOS
            is_opencv = 'opencv-python' in str(resolved_module_name).lower()
            is_macos = self._is_macos
            timeout_seconds = 900 if (is_opencv and is_macos) else None
            
            try:
                ok, output = self._run_pip_command(cmd_modules, timeout_seconds=timeout_seconds)
                
                if not ok:
                    error_msg = output
                    print(f"Failed to install {module_name} to modules directory: {error_msg}")
                    
                    # Special handling for opencv-python on macOS - try pre-compiled wheels
                    if is_opencv and is_macos:
                        print(f"Default opencv installation failed on macOS, trying pre-compiled wheels...")
                        self._update_installation_detail("Trying a precompiled OpenCV variant for macOS...")
                        return self._install_opencv_with_precompiled_wheels(resolved_module_name)
                    
                    # Check if it's a permission error and try alternative approach
                    elif "PermissionError" in error_msg or "Access is denied" in error_msg:
                        print(f"Permission error detected. Trying installation without --upgrade for {module_name}...")
                        
                        # Try without --upgrade to avoid file conflicts
                        cmd_modules_no_upgrade = [
                            self.python_executable, 
                            "-m", "pip", 
                            "install", 
                            resolved_module_name, 
                            "--target", 
                            self.module_directory,
                            "--no-deps",
                            "--force-reinstall"
                        ]
                        cmd_modules_no_upgrade.extend([
                            "--disable-pip-version-check",
                            "--no-input",
                            "--progress-bar", "off",
                            "--retries", "2",
                            "--default-timeout", "60",
                        ])
                        
                        ok_retry, output_retry = self._run_pip_command(cmd_modules_no_upgrade, timeout_seconds=timeout_seconds)
                        if not ok_retry:
                            print(f"Retry also failed for {module_name}: {output_retry}")
                            self.installation_errors[module_name] = output_retry
                            return False
                        else:
                            print(f"Successfully installed {module_name} to modules directory (retry)")
                    else:
                        self.installation_errors[module_name] = error_msg
                        return False
                else:
                    print(f"Successfully installed {module_name} to modules directory")
                    
            except subprocess.TimeoutExpired:
                print(f"Installation of {module_name} timed out after {timeout_seconds} seconds")
                if is_opencv and is_macos:
                    print(f"Timeout detected for opencv on macOS, trying pre-compiled wheels...")
                    self._update_installation_detail("OpenCV took longer than expected. Trying an alternative binary wheel...")
                    return self._install_opencv_with_precompiled_wheels(resolved_module_name)
                else:
                    self.installation_errors[module_name] = f"Installation timed out after {timeout_seconds} seconds"
                    return False
                
            # After successful installation, ensure Blender can locate the new module
            self._sync_module_directory_into_sys_path()

            # Reload import caches so newly installed modules are discoverable
            importlib.invalidate_caches()

            print(f"Finished installing {module_name}")
            return True
                
        except Exception as e:
            error_message = str(e)
            self.installation_errors[module_name] = error_message
            print(f"Exception during installation of {module_name}: {error_message}")
            return False
    
    def _remove_unusable_numpy(self):
        """Drop a NumPy copy made for another Python: it would hide the one Blender ships."""
        path = os.path.join(self.module_directory or "", "numpy")
        if self.module_directory and os.path.isdir(path) and package_problem(path):
            print(f"Removing unusable NumPy copy: {path}")
            shutil.rmtree(path, ignore_errors=True)

    def check_dependencies(self):
        """
        Check if all dependencies are installed.
        
        Returns:
            list: A list of missing module info (install names).
        """
        self.missing_modules = []
        self._remove_unusable_numpy()
        
        for module_info in self.dependencies:
            if not self._is_module_installed(module_info):
                # Extract install name for missing list
                if isinstance(module_info, list) and len(module_info) == 2:
                    install_name = module_info[0]
                    folder_info = module_info[1]
                    if isinstance(folder_info, list):
                        print(f"Module {install_name} (folders: {folder_info}) is not installed.")
                    else:
                        print(f"Module {install_name} (folder: {folder_info}) is not installed.")
                else:
                    install_name = module_info
                    print(f"Module {install_name} is not installed.")
                
                self.missing_modules.append(module_info)
        
        return self.missing_modules
    
    def install_dependencies(self):
        """
        Install all missing dependencies synchronously.
        
        Returns:
            tuple: (success, results_dict)
                - success: True if all installations succeeded, False otherwise
                - results_dict: Dictionary with module names as keys and 
                  installation status as values
        """
        if not self.missing_modules:
            self.check_dependencies()
            
        results = {}
        all_success = True
        
        for module_info in self.missing_modules:
            # Extract install name
            if isinstance(module_info, list) and len(module_info) == 2:
                install_name = module_info[0]
                folder_info = module_info[1]
                if isinstance(folder_info, list):
                    print(f"Installing {install_name} (expects folders: {folder_info})...")
                else:
                    print(f"Installing {install_name} (expects folder: {folder_info})...")
            else:
                install_name = module_info
                print(f"Installing {install_name}...")
            
            success = self._install_module(install_name)
            results[install_name] = success
            
            if not success:
                all_success = False
        
        return all_success, results
    
    def ensure_dependencies(self):
        """
        Check and install all dependencies in one step.
        
        Returns:
            bool: True if all dependencies are now available, False otherwise.
        """
        missing = self.check_dependencies()
        
        if missing:
            print(f"Missing dependencies: {missing}")
            success, results = self.install_dependencies()
            
            if not success:
                print("Some dependencies could not be installed.")
                for install_name, installed in results.items():
                    if not installed:
                        error = self.installation_errors.get(install_name, "Unknown error")
                        print(f"Failed to install {install_name}: {error}")
                return False
                
            # Verify installation was successful by checking again with pip
            still_missing = self.check_dependencies()
            if still_missing:
                print(f"Dependencies still missing after installation: {still_missing}")
                return False
                
        return True
    
    def _install_opencv_headless_fallback(self):
        """
        Fallback method to install opencv-python-headless if regular opencv-python fails.
        Uses a known working version with reliable pre-compiled wheels.
        
        Returns:
            bool: True if installation was successful, False otherwise.
        """
        module_name = "opencv-python-headless"
        print(f"Trying fallback installation with {module_name}...")
        
        try:
            # Get the known working headless version with pre-compiled wheels
            opencv_package = self._get_opencv_version_for_precompiled(is_headless=True)
            
            cmd = [
                self.python_executable,
                "-m", "pip",
                "install",
                opencv_package,
                "--target", self.module_directory,
                "--no-deps",
                "--only-binary=:all:"
            ]
            
            result = subprocess.run(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                check=False
            )
            
            if result.returncode == 0:
                print(f"Successfully installed {module_name} as fallback")
                
                # Add to sys.path
                if self.module_directory not in sys.path:
                    sys.path.append(self.module_directory)
                
                return True
            else:
                print(f"Fallback installation also failed: {result.stderr}")
                return False
                
        except Exception as e:
            print(f"Exception during fallback installation: {e}")
            return False
    
    def _get_opencv_version_for_precompiled(self, is_headless=False):
        """
        Get a known working opencv version that has reliable pre-compiled wheels.
        This is used specifically for the timeout fallback scenario on macOS.
        
        Returns:
            str: Package name with a known working version that has pre-compiled wheels.
        """
        py_version = (sys.version_info.major, sys.version_info.minor)
        fallback_version = "4.11.0.86" if py_version >= (3, 13) else "4.10.0.84"
        package_name = "opencv-python-headless" if is_headless else "opencv-python"
        print(f"Using known working version with pre-compiled wheels: {package_name}=={fallback_version}")
        return f"{package_name}=={fallback_version}"
    
    def _install_opencv_with_precompiled_wheels(self, module_name):
        """
        Install opencv-python using pre-compiled wheels to avoid compilation issues on macOS.
        Uses a known working version that has reliable pre-compiled wheels.
        
        Returns:
            bool: True if installation was successful, False otherwise.
        """
        try:
            print(f"Installing {module_name} with pre-compiled wheels for macOS...")
            self._update_installation_detail("Trying an alternative precompiled OpenCV wheel for macOS...")
            
            # Determine if we need headless version and get known working version with pre-compiled wheels
            is_headless = 'headless' in module_name.lower()
            opencv_package = self._get_opencv_version_for_precompiled(is_headless)
            
            cmd = [
                self.python_executable,
                "-m", "pip",
                "install",
                opencv_package,
                "--target", self.module_directory,
                "--no-deps",
                "--only-binary=:all:",
                "--prefer-binary",
                "--force-reinstall"
            ]
            
            print(f"Executing command: {' '.join(cmd)}")
            
            result = subprocess.run(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                check=False
            )
            
            if result.returncode == 0:
                print(f"Successfully installed {opencv_package} with pre-compiled wheels")
                
                # Add to sys.path
                self._sync_module_directory_into_sys_path()
                
                return True
            else:
                print(f"Failed to install {opencv_package} with pre-compiled wheels: {result.stderr}")
                
                # Try headless version as fallback if main opencv failed
                if 'headless' not in module_name.lower():
                    print("Trying opencv-python-headless as fallback...")
                    return self._install_opencv_headless_fallback()
                
                self.installation_errors[module_name] = result.stderr
                return False
                
        except Exception as e:
            print(f"Exception during opencv pre-compiled wheel installation: {e}")
            self.installation_errors[module_name] = str(e)
            return False
