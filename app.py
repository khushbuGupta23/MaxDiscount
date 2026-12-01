import os
import threading
import traceback
import logging
from flask import Flask, Request, jsonify

import engine

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

engine.CONFIG_FILE = os.path.join(BASE_DIR, "config.json")
engine.TOKEN_CACHE_FILE = "/tmp/.token_cache.json"

flask_app = Flask(__name__)
_lock = threading.Lock()

@flask_app.route("/", methods=["GET"])
def health():
    return "Max Discount Engine is up", 200

@flask_app.route("/run", methods=["GET", "POST"])
def run_engine():
    if not _lock.acquire(blocking=False):
        return jsonify({"status": "busy", "message": "A run is already in progress"}), 409
    try:
        engine.main()
        return jsonify({"status": "success"}), 200
    except Exception as e:
        logging.getLogger().exception("Engine run failed")
        traceback.print_exc()
        return jsonify({"status": "error", "message": str(e)}), 500
    finally:
        _lock.release()

# Catalyst Function Entry Point
def handler(req: Request):
    with flask_app.request_context(req.environ):
        return flask_app.full_dispatch_request()

if __name__ == "__main__":
    port = int(os.getenv("X_ZOHO_CATALYST_LISTEN_PORT", 9000))
    flask_app.run(host="0.0.0.0", port=port)