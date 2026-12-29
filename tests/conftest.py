import os

from cryptography.fernet import Fernet

# this is a throwaway Fernet key for this pytest process. CI has no .env.
# it lives in memory only so it cannot land in git or Actions logs.
os.environ["SECRET_ENCRYPTION_KEY"] = Fernet.generate_key().decode()
os.environ.setdefault(
    "DELIVERY_QUEUE_URL",
    "https://sqs.us-east-1.amazonaws.com/123/hookitagain-delivery",
)
