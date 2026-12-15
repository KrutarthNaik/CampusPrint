import os
from werkzeug.middleware.proxy_fix import ProxyFix

from app import app, init

if os.getenv("AUTO_RUN_MIGRATIONS", "0" if os.getenv("VERCEL") else "1") == "1":
    with app.app_context():
        init()

if os.getenv("TRUST_PROXY_HEADERS") == "1":
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

application = app
