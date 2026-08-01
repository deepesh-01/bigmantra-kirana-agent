"""Domain layer for the BigMantra kirana ops agent.

This package holds the *substrate*: database access, schema, money arithmetic,
GST computation and unit handling. It deliberately contains no agent code, no
tool definitions and no Telegram transport — those sit on top of this.

Everything monetary in this package is an ``int`` number of **paise**.
There is no ``float`` anywhere in the monetary or stock path.
"""

__all__ = ["db", "gst", "migrate", "money", "seed", "units"]
