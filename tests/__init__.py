import os

os.environ["AUDIT_LOG"] = "off"     # tests never write to the real audit log
os.environ["OBSERVABILITY"] = "off"  # ... nor to ai_usage / job_runs, and send no alerts
os.environ.pop("OPS_ALERT_TO", None)
os.environ["LOOKUP_CACHE_SECONDS"] = "0"   # no cached TaskSprint reads between tests
os.environ["AI_ROUTER"] = "off"            # one model, as the tests expect (the router has its own tests)
