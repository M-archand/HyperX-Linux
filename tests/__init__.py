import logging

# The app's log goes nowhere during tests; a test that checks a log message uses assertLogs.
logging.getLogger("hyperx_linux").addHandler(logging.NullHandler())
