"""Biblion entry point: ``python app.py`` runs it locally; Gunicorn imports ``wsgi:app``."""

import os

from biblion.factory import create_app

app = create_app()


if __name__ == "__main__":
    debug_mode = os.environ.get("FLASK_DEBUG", "0") == "1"
    ai = "configured" if app.config.get("GEMINI_API_KEY") else "not configured (add GEMINI_API_KEY)"
    print(f"\n  {app.config['APP_NAME']} for {app.config['INSTITUTION']['name']}"
          f"\n  Open http://{app.config['HOST']}:{app.config['PORT']}"
          f"\n  {app.config['AI_NAME']}: {ai}\n")
    app.run(host=app.config["HOST"], port=app.config["PORT"], debug=debug_mode, use_reloader=debug_mode)
