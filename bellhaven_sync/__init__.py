"""Bellhaven -> CRM ownership sync.

Scrapes the Bellhaven Senior Living website, compares every community against the
CRM, and produces reviewable change proposals. Nothing is written to the CRM until
a reviewer approves a proposal in the review app.
"""

__version__ = "1.0.0"
