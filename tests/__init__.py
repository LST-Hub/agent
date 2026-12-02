import os

os.environ["AUDIT_LOG"] = "off"     # tests never write to the real audit log
