"""
Channel Adapter Package for Fixdesk Support Desk
"""

from backend.support.channels.telegram import TelegramAdapter
from backend.support.channels.email import EmailAdapter
from backend.support.channels.slack import SlackAdapter, SlackAdapterStub
from backend.support.channels.teams import TeamsAdapterStub

__all__ = [
    "TelegramAdapter",
    "EmailAdapter",
    "SlackAdapter",
    "SlackAdapterStub",
    "TeamsAdapterStub",
]
