"""Discord guild message search API wrapper."""

import asyncio
from typing import TYPE_CHECKING, Any

import aiohttp
from discord import HTTPException, RateLimited
from discord.http import Route

from modules.errors import SearchError
from modules.result import Err, Ok, Result

if TYPE_CHECKING:
    from collections.abc import Callable

    from discord.http import HTTPClient

    from modules.dtypes import ChannelId, GuildId, MessageId, UserId


async def _guild_search[T](
    http: HTTPClient,
    guild_id: GuildId,
    params: Any,  # noqa: ANN401
    on_200: Callable[[Any], Result[T, SearchError]],
    max_retries: int = 3,
) -> Result[T, SearchError]:
    """Run a guild message search.

    Bucket accounting, pre-emptive throttling and 429 retries belong to discord.py's
    HTTPClient - `guild_id` is a major parameter, so concurrent callers queue on one
    per-guild bucket instead of stampeding it.

    Index warming is ours: Discord answers 202 with a retry_after body instead of
    results. `request` hands back a parsed body for any 2xx without telling us the
    status, so a result is whatever carries `total_results`.
    """
    route = Route("GET", "/guilds/{guild_id}/messages/search", guild_id=guild_id)
    for attempt in range(max_retries):
        try:
            data = await http.request(route, params=params)
        except RateLimited as e:
            return Err(SearchError(f"Rate limited by Discord for {e.retry_after:.0f}s"))
        except HTTPException as e:
            return Err(SearchError(f"HTTP {e.status} from Discord API"))
        except (TimeoutError, ValueError, aiohttp.ClientError) as e:
            return Err(SearchError(f"API error: {type(e).__name__}"))

        if not isinstance(data, dict):
            return Err(SearchError("Non-JSON response from Discord API"))
        if "total_results" in data:
            return on_200(data)
        await asyncio.sleep(float(data.get("retry_after", 2**attempt)))
    return Err(SearchError("Search index not ready after retries"))


def _total_results(data: Any) -> Result[int, SearchError]:  # noqa: ANN401
    return Ok(data.get("total_results", 0))


async def count_messages_in_range(
    http: HTTPClient,
    guild_id: GuildId,
    channel_id: ChannelId,
    lo_id: MessageId,
    hi_id: MessageId,
    max_retries: int = 3,
) -> Result[int, SearchError]:
    """Count messages in a channel within a snowflake ID range."""
    return await _guild_search(
        http,
        guild_id,
        {"channel_id": [channel_id], "min_id": lo_id, "max_id": hi_id, "limit": 1, "include_nsfw": "true"},
        _total_results,
        max_retries=max_retries,
    )


async def fetch_author_stats(
    http: HTTPClient,
    guild_id: GuildId,
    user_id: UserId,
    max_retries: int = 5,
) -> Result[tuple[int, str | None], SearchError]:
    """Return (message_count, last_message_timestamp) for a user in the guild.

    Timestamp is ISO-8601 or None if the user has no messages.
    """

    def extract(data: Any) -> Result[tuple[int, str | None], SearchError]:  # noqa: ANN401
        count: int = data.get("total_results", 0)
        for group in data.get("messages", []):
            for msg in group:
                if msg.get("hit") is True:
                    return Ok((count, msg["timestamp"]))
        return Ok((count, None))

    return await _guild_search(
        http,
        guild_id,
        {"author_id": user_id, "sort_by": "timestamp", "sort_order": "desc", "limit": 1, "include_nsfw": "true"},
        extract,
        max_retries=max_retries,
    )
