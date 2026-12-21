# Redacts tokens and keys from every log line, whichever way the app is started.
# logsafe.py is a copy: the master is in the security-audit repo.
from . import logsafe

logsafe.install()
