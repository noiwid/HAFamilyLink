"""Main FastAPI application for Family Link Auth."""
import logging
import os
from contextlib import asynccontextmanager
from urllib.parse import urlparse
import secrets
import sys
from pathlib import Path

from fastapi import FastAPI, Depends, HTTPException, BackgroundTasks, Request
from fastapi.responses import HTMLResponse, FileResponse
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.cors import CORSMiddleware
import uvicorn

from app.auth.browser import BrowserAuthManager
from app.storage.file_storage import SharedStorage
from app.config import get_config, normalize_language
from app.translations import get_translations

# Configure logging
config = get_config()
logging.basicConfig(
    level=config.log_level.upper(),
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    stream=sys.stdout
)

_LOGGER = logging.getLogger(__name__)

@asynccontextmanager
async def lifespan(_app: FastAPI):
    """Start the browser manager, and clean it up on shutdown."""
    await startup_event()
    yield
    await shutdown_event()


# Create FastAPI app
app = FastAPI(
    title="Google Family Link Auth Service",
    description="Authentication service for Google Family Link integration",
    version="1.0.0",
    lifespan=lifespan,
)

# CORS configuration — restrict to local HA origins
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:8123",
        "http://homeassistant.local:8123",
        "http://supervisor:8123",
        "http://homeassistant:8123",
    ],
    allow_credentials=False,
    allow_methods=["GET", "POST", "DELETE"],
    allow_headers=["*"],
)

# API key for protecting the auth-flow endpoints (optional, env-provided)
_API_KEY = os.getenv("API_KEY", "")
# Supervisor add-on (HA OS/Supervised) injects SUPERVISOR_TOKEN; run.sh also
# sets ADDON_MODE=1. In that mode the integration reads the generated cookie key
# from /share/familylink with zero config; in Docker standalone the user copies
# it from the container log into the integration's API-key field.
_ADDON_MODE = bool(os.getenv("SUPERVISOR_TOKEN") or os.getenv("ADDON_MODE"))

# Global instances
storage = SharedStorage(config.share_dir)
browser_manager = None


def _load_or_create_cookie_api_key() -> str:
    """Return the cookie-endpoint key, generating and persisting one if needed.

    /api/cookies hands out full Google session cookies — left open, anyone
    on the LAN (e.g. the supervised child) could grab a parent session and
    bypass Family Link entirely. The API_KEY environment variable takes
    precedence; otherwise a key is generated once and persisted in the
    shared directory. The add-on integration reads it from
    /share/familylink/api_key; a standalone user copies it from the log.
    """
    if _API_KEY:
        return _API_KEY
    key_path = Path(config.share_dir) / "api_key"
    key = ""
    try:
        key = key_path.read_text().strip()
    except OSError:
        pass
    if not key:
        key = secrets.token_urlsafe(32)
        # Created owner-only: no window where the key is readable by others
        fd = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(key)
        os.chmod(key_path, 0o600)  # an existing empty file keeps its old mode otherwise
        _LOGGER.info(f"Generated cookie API key at {key_path}")
    if not _ADDON_MODE:
        # The container log is only readable by whoever runs Docker on the host
        _LOGGER.warning(
            f"Cookie API key (no API_KEY set, generated and kept in {key_path}): {key} "
            "- enter it in the Home Assistant integration's API-key field."
        )
    return key


_COOKIE_API_KEY = _load_or_create_cookie_api_key()


def _check_key(request: Request, expected: str):
    """Validate the request key against the expected one (constant-time)."""
    key = request.headers.get("X-API-Key") or request.query_params.get("api_key") or ""
    # Bytes: compare_digest raises TypeError (a 500) on non-ASCII str
    if not secrets.compare_digest(key.encode(), expected.encode()):
        raise HTTPException(status_code=403, detail="Invalid or missing API key")


def _verify_api_key(request: Request):
    """Protection of the auth-flow endpoints: same site always, the key when API_KEY is set."""
    # Without a key the web UI is open on the LAN, but a page from another site
    # must not start logins: each one holds the only session slot for minutes
    origin = request.headers.get("origin")
    if origin and urlparse(origin).netloc != request.headers.get("host", ""):
        raise HTTPException(status_code=403, detail="Cross-site request refused")
    if not _API_KEY:
        return  # Auth flow stays usable from the local web UI without a key
    _check_key(request, _API_KEY)


def _request_language(request: Request) -> str:
    """The language option, else the first language the visitor's browser asks for."""
    if config.language:
        return config.language
    first = request.headers.get("accept-language", "").split(",", 1)[0].split(";", 1)[0]
    return normalize_language(first)


def _verify_cookie_api_key(request: Request):
    """Protect the cookie endpoints, in every mode."""
    _check_key(request, _COOKIE_API_KEY)


async def startup_event():
    """Initialize services on startup."""
    global browser_manager
    _LOGGER.info("Starting Family Link Auth Service")
    if os.getenv("LANGUAGE", "") not in ("", config.language):
        _LOGGER.warning(
            f"Language '{os.getenv('LANGUAGE')}' is used as '{config.language}': the browser needs a "
            f"hyphen, an underscore breaks the Google sign-in page (#209)"
        )
    _LOGGER.info(f"Configuration: log_level={config.log_level}, auth_timeout={config.auth_timeout}s")

    try:
        browser_manager = BrowserAuthManager(
            auth_timeout=config.auth_timeout,
            language=config.language,
            timezone=config.timezone,
            storage=storage,
        )
        await browser_manager.initialize()
        _LOGGER.info("Service started successfully")
    except Exception as e:
        _LOGGER.error(f"Failed to start service: {e}")
        raise


async def shutdown_event():
    """Cleanup on shutdown."""
    _LOGGER.info("Shutting down Family Link Auth Service")
    if browser_manager:
        await browser_manager.cleanup()


@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    """Serve the main authentication interface."""
    t = get_translations(_request_language(request))
    # This page is reachable without authentication, so it never carries the
    # VNC password, not even a default one: the browser view behind noVNC
    # shows a live Google session. The password is the vnc_password option,
    # or the one generated at start and printed in the add-on log.
    novnc_password_param = ""
    novnc_password_hint = t['novnc_password_custom_hint']
    html_content = f"""
<!DOCTYPE html>
<html lang="{t['html_lang']}">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>{t['title']}</title>
    <style>
        * {{
            margin: 0;
            padding: 0;
            box-sizing: border-box;
        }}

        body {{
            font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, 'Helvetica Neue', Arial, sans-serif;
            background: linear-gradient(135deg, #667eea 0%, #764ba2 100%);
            min-height: 100vh;
            display: flex;
            align-items: center;
            justify-content: center;
            padding: 20px;
        }}

        .container {{
            background: white;
            border-radius: 16px;
            padding: 40px;
            max-width: 500px;
            width: 100%;
            box-shadow: 0 20px 60px rgba(0,0,0,0.3);
        }}

        h1 {{
            color: #333;
            margin-bottom: 10px;
            font-size: 28px;
            display: flex;
            align-items: center;
            gap: 10px;
        }}

        .subtitle {{
            color: #666;
            margin-bottom: 30px;
            font-size: 14px;
            line-height: 1.5;
        }}

        .status {{
            padding: 15px;
            border-radius: 8px;
            margin-bottom: 20px;
            display: none;
        }}

        .status.success {{
            background: #d4edda;
            color: #155724;
            border: 1px solid #c3e6cb;
        }}

        .status.error {{
            background: #f8d7da;
            color: #721c24;
            border: 1px solid #f5c6cb;
        }}

        .status.info {{
            background: #d1ecf1;
            color: #0c5460;
            border: 1px solid #bee5eb;
        }}

        button {{
            width: 100%;
            padding: 16px;
            background: #667eea;
            color: white;
            border: none;
            border-radius: 8px;
            font-size: 16px;
            font-weight: 600;
            cursor: pointer;
            transition: all 0.3s;
            display: flex;
            align-items: center;
            justify-content: center;
            gap: 10px;
        }}

        button:hover:not(:disabled) {{
            background: #5568d3;
            transform: translateY(-2px);
            box-shadow: 0 4px 12px rgba(102, 126, 234, 0.4);
        }}

        button:disabled {{
            background: #ccc;
            cursor: not-allowed;
            transform: none;
        }}

        .instructions {{
            background: #f8f9fa;
            border-radius: 8px;
            padding: 20px;
            margin-top: 20px;
        }}

        .instructions h3 {{
            color: #333;
            margin-bottom: 10px;
            font-size: 16px;
        }}

        .instructions ol {{
            margin-left: 20px;
            color: #666;
            font-size: 14px;
            line-height: 1.8;
        }}

        .instructions li {{
            margin-bottom: 8px;
        }}

        .loader {{
            border: 3px solid #f3f3f3;
            border-top: 3px solid #667eea;
            border-radius: 50%;
            width: 20px;
            height: 20px;
            animation: spin 1s linear infinite;
        }}

        @keyframes spin {{
            0% {{ transform: rotate(0deg); }}
            100% {{ transform: rotate(360deg); }}
        }}

        .info-box {{
            background: #e7f3ff;
            border-left: 4px solid #2196F3;
            padding: 15px;
            margin-top: 20px;
            border-radius: 4px;
            font-size: 14px;
            color: #1976D2;
        }}

        .novnc-link {{
            display: inline-block;
            margin-top: 10px;
            padding: 8px 16px;
            background: #2196F3;
            color: white;
            text-decoration: none;
            border-radius: 6px;
            font-weight: 500;
            font-size: 14px;
            transition: background 0.2s;
        }}

        .novnc-link:hover {{
            background: #1976D2;
        }}

        .novnc-hint {{
            margin-top: 8px;
            font-size: 12px;
            color: #666;
        }}
    </style>
</head>
<body>
    <div class="container">
        <h1>🔐 Google Family Link</h1>
        <p class="subtitle">{t['subtitle']}</p>

        <div id="status" class="status"></div>

        <button id="authButton" onclick="startAuth()">
            {t['start_auth']}
        </button>

        <div class="instructions">
            <h3>📋 {t['instructions_title']}</h3>
            <ol>
                <li>{t['instruction_1']}</li>
                <li>{t['instruction_2']}</li>
                <li>{t['instruction_3']}</li>
                <li>{t['instruction_4']}</li>
                <li>{t['instruction_5']}</li>
                <li>{t['instruction_6']}</li>
                <li>{t['instruction_7']}</li>
            </ol>
        </div>

        <div class="info-box">
            💡 <strong>{t['info_label']}</strong> {t['info_note']}<br>
            <a id="novnc-link" class="novnc-link" href="#" target="_blank">🖥️ {t['novnc_link_text']}</a>
            <div class="novnc-hint">{novnc_password_hint}</div>
        </div>
    </div>

    <script>
        // Translations for JS
        const T = {{
            starting: "{t['starting']}",
            waiting: "{t['waiting']}",
            auth_starting: "{t['auth_starting']}",
            browser_open: "{t['browser_open']}",
            start_failed: "{t['start_failed']}",
            retry: "{t['retry']}",
            auth_success: "{t['auth_success']}",
            auth_completed: "{t['auth_completed']}",
            auth_timeout: "{t['auth_timeout']}",
            retry_auth: "{t['retry_auth']}",
            auth_error: "{t['auth_error']}",
            unknown_error: "{t['unknown_error']}",
            cookies_exist: "{t['cookies_exist']}",
            start_error: "{t['start_error']}"
        }};

        // Build noVNC URL dynamically based on current host
        const novncUrl = window.location.protocol + '//' + window.location.hostname + ':6080/vnc.html?autoconnect=true{novnc_password_param}';
        document.getElementById('novnc-link').href = novncUrl;

        // Forward the API key (if the page was opened with ?api_key=...) to the
        // protected endpoints, so the UI keeps working when API_KEY is set
        const apiKey = new URLSearchParams(window.location.search).get('api_key');
        const apiHeaders = apiKey ? {{'X-API-Key': apiKey}} : {{}};

        let sessionId = null;
        let statusCheckInterval = null;

        async function startAuth() {{
            const button = document.getElementById('authButton');
            const status = document.getElementById('status');

            button.disabled = true;
            button.innerHTML = '<div class="loader"></div><span>' + T.starting + '</span>';

            try {{
                showStatus("🔄 " + T.auth_starting, "info");

                const response = await fetch('/api/auth/start', {{
                    method: 'POST',
                    headers: apiHeaders
                }});

                if (!response.ok) {{
                    throw new Error(T.start_error);
                }}

                const data = await response.json();
                sessionId = data.session_id;

                showStatus("🌐 " + T.browser_open, "info");
                button.innerHTML = '<div class="loader"></div><span>' + T.waiting + '</span>';

                // Start checking status
                statusCheckInterval = setInterval(checkAuthStatus, 2000);

            }} catch (error) {{
                showStatus("❌ " + T.start_failed + error.message, "error");
                button.disabled = false;
                button.innerHTML = T.retry;
            }}
        }}

        async function checkAuthStatus() {{
            if (!sessionId) return;

            try {{
                const response = await fetch(`/api/auth/status/${{sessionId}}`, {{headers: apiHeaders}});
                const data = await response.json();

                if (data.status === 'completed') {{
                    clearInterval(statusCheckInterval);
                    const msg = T.auth_success.replace('{{count}}', data.cookie_count);
                    showStatus("✅ " + msg, 'success');

                    const button = document.getElementById('authButton');
                    button.innerHTML = '✓ ' + T.auth_completed;
                    button.style.background = '#28a745';

                }} else if (data.status === 'timeout') {{
                    clearInterval(statusCheckInterval);
                    showStatus("⏱️ " + T.auth_timeout, "error");

                    const button = document.getElementById('authButton');
                    button.disabled = false;
                    button.innerHTML = T.retry_auth;

                }} else if (data.status === 'error') {{
                    clearInterval(statusCheckInterval);
                    showStatus("❌ " + T.auth_error + (data.error || T.unknown_error), "error");

                    const button = document.getElementById('authButton');
                    button.disabled = false;
                    button.innerHTML = T.retry_auth;
                }}

            }} catch (error) {{
                console.error('Status check failed:', error);
            }}
        }}

        function showStatus(message, type) {{
            const status = document.getElementById('status');
            status.textContent = message;
            status.className = `status ${{type}}`;
            status.style.display = 'block';
        }}

        // Check if cookies already exist
        window.addEventListener('load', async () => {{
            try {{
                const response = await fetch('/api/cookies/check');
                const data = await response.json();

                if (data.exists) {{
                    showStatus("✓ " + T.cookies_exist, "success");
                }}
            }} catch (error) {{
                // Ignore errors on initial check
            }}
        }});
    </script>
</body>
</html>
    """
    return HTMLResponse(content=html_content)


@app.get("/api/health")
async def health_check():
    """Health check endpoint."""
    return {
        "status": "healthy",
        "service": "familylink-auth",
        "version": "1.0.0"
    }


@app.post("/api/auth/start")
async def start_authentication(request: Request, _: None = Depends(_verify_api_key)):
    """Start browser authentication flow."""
    if browser_manager is None:
        raise HTTPException(status_code=503, detail="Service not ready")
    try:
        session_id = await browser_manager.start_auth_session(language=_request_language(request))
        _LOGGER.info(f"Started auth session: {session_id}")
        return {
            "session_id": session_id,
            "status": "started",
            "message": "Authentication session started"
        }
    except Exception as e:
        _LOGGER.error(f"Failed to start auth: {e}")
        raise HTTPException(status_code=500, detail="Authentication start failed")


@app.get("/api/auth/status/{session_id}")
async def check_auth_status(session_id: str, _: None = Depends(_verify_api_key)):
    """Check authentication status."""
    if browser_manager is None:
        raise HTTPException(status_code=503, detail="Service not ready")
    status = await browser_manager.get_session_status(session_id)
    return status


@app.get("/api/cookies/check")
async def check_cookies():
    """Check if cookies exist."""
    exists = await storage.check_exists()
    return {"exists": exists}


@app.get("/api/cookies")
async def get_cookies(_: None = Depends(_verify_cookie_api_key)):
    """Retrieve stored cookies (for integration)."""
    try:
        cookies = await storage.load_cookies()
        return {
            "cookies": cookies,
            "status": "success",
            "count": len(cookies)
        }
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="No cookies found")
    except Exception as e:
        _LOGGER.error(f"Failed to load cookies: {e}")
        raise HTTPException(status_code=500, detail="Failed to load cookies")


@app.delete("/api/cookies")
async def delete_cookies(_: None = Depends(_verify_cookie_api_key)):
    """Delete stored cookies."""
    try:
        await storage.clear_cookies()
        return {"status": "success", "message": "Cookies deleted"}
    except Exception as e:
        _LOGGER.error(f"Failed to delete cookies: {e}")
        raise HTTPException(status_code=500, detail="Failed to delete cookies")


if __name__ == "__main__":
    uvicorn.run(
        app,
        host=config.host,
        port=config.port,
        log_level=config.log_level.lower()
    )
