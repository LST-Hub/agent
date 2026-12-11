import os

os.environ["AUDIT_LOG"] = "off"     # tests never write to the real audit log
os.environ["OBSERVABILITY"] = "off"  # ... nor to ai_usage / job_runs, and send no alerts
os.environ.pop("OPS_ALERT_TO", None)
