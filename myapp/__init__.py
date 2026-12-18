from flask import Flask

from myapp.logbuffer import install as install_log_buffer

app = Flask(__name__)
app.config['JSON_AS_ASCII'] = False
app.json.ensure_ascii = False

install_log_buffer()

from myapp import ai_news, ai_summary, feeds_status, admin, images, collected  # noqa: E402,F401
