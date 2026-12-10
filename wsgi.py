import os
from werkzeug.middleware.proxy_fix import ProxyFix

from app import app, init

with app.app_context():
    init()

if os.getenv("TRUST_PROXY_HEADERS") == "1":
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

application = app
