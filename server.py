import http.server
import socketserver
import os
import stat
import subprocess
import tempfile
import argparse

parser = argparse.ArgumentParser()
parser.add_argument("--config", default="Caddyfile", help="Path to the Caddyfile to edit")
parser.add_argument("--port", type=int, default=8080, help="Port to listen on")
parser.add_argument("--title", default="Caddyfile Editor", help="Custom title for the editor UI")
args = parser.parse_args()

CADDYFILE_PATH = os.path.abspath(args.config)
PORT = args.port
MAX_BODY_BYTES = 5 * 1024 * 1024  # 5 MiB is more than enough for a Caddyfile

def log_api(msg):
    print(f"[API] {msg}", flush=True)

class CaddyfileHandler(http.server.BaseHTTPRequestHandler):
    def send_text(self, code, text):
        body = text.encode('utf-8')
        self.send_response(code)
        self.send_header('Content-type', 'text/plain; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-cache')
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == '/api/branding':
            log_api(f"Serving branding: {args.title}")
            self.send_text(200, args.title)
            return

        if self.path == '/api/caddyfile':
            try:
                log_api(f"Reading Caddyfile: {CADDYFILE_PATH}")
                with open(CADDYFILE_PATH, 'r', encoding='utf-8') as f:
                    content = f.read()
                self.send_text(200, content)
            except Exception as e:
                log_api(f"Error reading Caddyfile: {str(e)}")
                self.send_text(500, f"Error reading file: {str(e)}")
        else:
            self.send_text(404, "Not found")

    def do_POST(self):
        if self.path != '/api/caddyfile':
            self.send_text(404, "Not found")
            return

        # Validate Content-Length before reading, to avoid crashes and unbounded reads.
        raw_length = self.headers.get('Content-Length')
        try:
            content_length = int(raw_length) if raw_length is not None else 0
        except (TypeError, ValueError):
            self.send_text(400, "Invalid Content-Length header.")
            return

        if content_length < 0 or content_length > MAX_BODY_BYTES:
            self.send_text(413, f"Request body too large (max {MAX_BODY_BYTES} bytes).")
            return

        try:
            post_data = self.rfile.read(content_length).decode('utf-8')
        except UnicodeDecodeError:
            self.send_text(400, "Request body must be valid UTF-8 text.")
            return

        log_api("Received save request. Validating...")

        tmp_path = None
        file_exists = os.path.exists(CADDYFILE_PATH)
        original_content = None
        applied = False

        def rollback():
            nonlocal applied
            if not applied:
                return
            applied = False
            try:
                if original_content is not None:
                    with open(CADDYFILE_PATH, 'w', encoding='utf-8') as f:
                        f.write(original_content)
                        f.flush()
                        os.fsync(f.fileno())
                    log_api("Rolled back to the previous Caddyfile.")
                elif os.path.exists(CADDYFILE_PATH):
                    os.remove(CADDYFILE_PATH)
                    log_api("Removed newly created Caddyfile after failed reload.")
            except Exception as e:
                log_api(f"Rollback FAILED: {str(e)}")

        def write_config(text):
            """Write the config atomically when possible, else in place.

            Atomic rename needs write access to the *directory*. A setup that only
            grants write access to the Caddyfile itself (e.g. /etc/caddy owned by
            root) cannot create a temp file next to it, so fall back to an in-place
            write, which only needs write access to the file.
            """
            mode = stat.S_IMODE(os.stat(CADDYFILE_PATH).st_mode) if file_exists else 0o644
            try:
                fd, new_path = tempfile.mkstemp(
                    dir=os.path.dirname(CADDYFILE_PATH) or ".",
                    prefix=".caddyfile-", suffix=".tmp"
                )
            except OSError as e:
                log_api(f"Atomic write unavailable ({str(e)}); writing in place.")
                with open(CADDYFILE_PATH, 'w', encoding='utf-8') as f:
                    f.write(text)
                    f.flush()
                    os.fsync(f.fileno())
                return

            try:
                with os.fdopen(fd, 'w', encoding='utf-8') as f:
                    f.write(text)
                    f.flush()
                    os.fsync(f.fileno())
                os.chmod(new_path, mode)
                os.replace(new_path, CADDYFILE_PATH)
            except Exception:
                if os.path.exists(new_path):
                    os.remove(new_path)
                raise

        try:
            with tempfile.NamedTemporaryFile(mode='w', delete=False, encoding='utf-8', suffix=".caddyfile") as tmp:
                tmp.write(post_data)
                tmp_path = tmp.name

            # Format
            log_api(f"Running: caddy fmt --overwrite {tmp_path}")
            format_process = subprocess.run(
                ['caddy', 'fmt', '--overwrite', tmp_path],
                capture_output=True, text=True
            )

            if format_process.returncode != 0:
                out = format_process.stdout or ""
                err = format_process.stderr or ""
                log_api(f"Formatting FAILED (code {format_process.returncode})")
                log_api(f"STDOUT: {out}")
                log_api(f"STDERR: {err}")
                self.send_text(400, f"Formatting failed (exit {format_process.returncode}):\n{out}\n{err}")
                return

            # Read the formatted content: this is exactly what we will validate and save,
            # so there is no mismatch between the validated and the persisted config.
            with open(tmp_path, 'r', encoding='utf-8') as f:
                formatted = f.read()

            # Validate
            log_api(f"Running: caddy validate --config {tmp_path} --adapter caddyfile")
            validate_process = subprocess.run(
                ['caddy', 'validate', '--config', tmp_path, '--adapter', 'caddyfile'],
                capture_output=True, text=True
            )

            if validate_process.returncode != 0:
                out = validate_process.stdout or ""
                err = validate_process.stderr or ""
                log_api(f"Validation FAILED (code {validate_process.returncode})")
                log_api(f"STDOUT: {out}")
                log_api(f"STDERR: {err}")
                self.send_text(400, f"Validation failed (exit {validate_process.returncode}):\n{out}\n{err}")
                return

            # Keep the current config in memory so we can roll back if the reload
            # fails. This needs no extra write access to the config directory.
            if file_exists:
                with open(CADDYFILE_PATH, 'r', encoding='utf-8') as f:
                    original_content = f.read()

            log_api(f"Writing validated config to {CADDYFILE_PATH}")
            applied = True
            write_config(formatted)

            # Reload
            log_api(f"Running: caddy reload --config {CADDYFILE_PATH} --adapter caddyfile")
            reload_process = subprocess.run(
                ['caddy', 'reload', '--config', CADDYFILE_PATH, '--adapter', 'caddyfile'],
                capture_output=True, text=True
            )

            if reload_process.returncode != 0:
                out = reload_process.stdout or ""
                err = reload_process.stderr or ""
                log_api(f"Reload FAILED (code {reload_process.returncode})")
                log_api(f"STDOUT: {out}")
                log_api(f"STDERR: {err}")

                rollback()
                self.send_text(500, f"Reload failed (exit {reload_process.returncode}):\n{out}\n{err}")
                return

            # Success: commit, so a later error cannot roll back a live config.
            applied = False
            log_api("Caddy reloaded successfully")
            self.send_text(200, f"Caddy reloaded successfully.\n{reload_process.stdout}\n{reload_process.stderr}")

        except Exception as e:
            log_api(f"Internal Server Error: {str(e)}")
            # If the new config was already applied, undo it.
            if applied:
                rollback()
            self.send_text(500, f"Backend Error: {str(e)}")
        finally:
            # Always clean up the temp file, even when formatting/validation fails early.
            if tmp_path and os.path.exists(tmp_path):
                os.remove(tmp_path)

# Find caddy path to help diagnostics
try:
    caddy_path = subprocess.check_output(['which', 'caddy'], text=True).strip()
    log_api(f"Caddy binary found at: {caddy_path}")
except Exception:
    log_api("Warning: 'caddy' not found in PATH via 'which'. subprocess calls might fail.")

# Atomic writes need write access to the directory that holds the Caddyfile
# (the config is written to a temp file next to it, then renamed). Report it so
# a misconfigured ACL is visible in the logs.
config_dir = os.path.dirname(CADDYFILE_PATH) or "."
try:
    with tempfile.NamedTemporaryFile(dir=config_dir, prefix=".caddyfile-probe-", delete=True):
        pass
    log_api(f"Atomic writes enabled (directory '{config_dir}' is writable).")
except OSError as e:
    log_api(f"Warning: directory '{config_dir}' is not writable ({str(e)}); "
            "atomic writes are unavailable, falling back to in-place writes. "
            "Grant the backend user write access to the directory (see README).")

httpd = socketserver.TCPServer(("", PORT), CaddyfileHandler)
log_api(f"Serving Caddyfile API on port {PORT}, editing {CADDYFILE_PATH}")
try:
    httpd.serve_forever()
except KeyboardInterrupt:
    log_api("Shutting down...")
finally:
    httpd.server_close()
