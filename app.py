"""Entry point when hosted. Start with:
    gunicorn --bind=0.0.0.0:8000 --workers 1 --threads 8 --timeout 120 app:app
One worker keeps the nightly QuickBooks check and invoice sending in one place.
"""
from billing.server import create_app

app = create_app()
