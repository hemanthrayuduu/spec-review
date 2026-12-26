"""The limits on open uploads: anyone may use the service, and it is capped in Azure (owner, 2026-12-25).

The engine and the gateway both read them here, and the site shows them. An environment variable PUBLIC_<NAME>
changes one, for example PUBLIC_REVIEWS_PER_VISITOR=1. The money caps are in Settings (SPEND_CAP_*), because every
paid run has them.
"""

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

FORM_ROOM = 100_000  # bytes a form adds to its files
NOTE_CHARS = 2000  # of a visitor's note on one requirement


class Limits(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="PUBLIC_", env_ignore_empty=True, extra="ignore")

    # One package
    files: int = Field(default=5, ge=1)
    upload_mb: int = Field(default=25, ge=1)
    pages: int = Field(default=40, ge=1)
    # One visitor, each UTC day
    reviews_per_visitor: int = Field(default=2, ge=0)  # one that failed gives its place back, unless it cost money or a lot of time
    tries_per_visitor: int = Field(default=10, ge=0)  # every upload counts, whatever came of it
    draft_requests_per_visitor: int = Field(default=10, ge=0)
    view_mb_per_visitor: int = Field(default=100, ge=1)  # reviews opened: about 10 MB for one with 40 pages
    download_mb_per_visitor: int = Field(default=150, ge=1)  # files
    # Everyone, each UTC day
    reviews: int = Field(default=60, ge=0)  # only those the engine took: junk must not use them up
    tries: int = Field(default=300, ge=0)  # every upload, because each one wakes the engine
    draft_requests: int = Field(default=200, ge=0)  # and so does each of these
    # At most 120 GB a month together; Azure charges about $0.09 for each one after 100. They are apart, so that nobody
    # can close the reviews by downloading files.
    view_mb: int = Field(default=2000, ge=1)
    download_mb: int = Field(default=2000, ge=1)
    # The queue, and what is kept
    waiting: int = Field(default=2, ge=0)  # reviews behind the one that runs
    drafts: int = Field(default=5, ge=1)  # sets of drafted files a visitor can make from one review
    keep_days: int = Field(default=7, ge=1)
