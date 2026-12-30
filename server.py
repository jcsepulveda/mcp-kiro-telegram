"""Kiro Telegram MCP Server."""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass
import html
import os
import re
import sys
import time

import dotenv
from fastmcp import FastMCP
import httpx


_TELEGRAM_ALLOWED_TAG_RE = re.compile(
    r"</?(?:b|strong|i|em|u|ins|s|strike|del|code|pre|blockquote|tg-spoiler|a)"
    r"(?:\s+[^<>]*)?>",
    re.IGNORECASE,
)
_FENCED_CODE_RE = re.compile(r"```([A-Za-z0-9_+-]*)[ \t]*\n(.*?)```", re.DOTALL)
_INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\((https?://[^\s)]+)\)")
_HTML_ENTITY_RE = re.compile(r"&(?!(?:amp|lt|gt|quot|#\d+|#x[0-9a-fA-F]+);)")


def _escape_html_preserving_entities(text: str) -> str:
    """Escape &, <, > for Telegram HTML without double-escaping valid entities."""
    text = _HTML_ENTITY_RE.sub("&amp;", text)
    return text.replace("<", "&lt;").replace(">", "&gt;")


def _format_blockquotes(text: str) -> str:
    """Group consecutive '>' (escaped as '&gt;') lines into <blockquote> blocks."""
    lines = text.split("\n")
    out: list[str] = []
    quote_buf: list[str] = []

    def flush_quote():
        if quote_buf:
            out.append("<blockquote>" + "\n".join(quote_buf) + "</blockquote>")
            quote_buf.clear()

    for line in lines:
        m = re.match(r"^[ \t]*&gt;[ \t]?(.*)$", line)
        if m:
            quote_buf.append(m.group(1))
        else:
            flush_quote()
            out.append(line)
    flush_quote()
    return "\n".join(out)


def format_telegram_html(text: str) -> str:
    """Convert Markdown and/or Telegram HTML into valid Telegram HTML.

    Preserves explicit Telegram HTML tags (<b>, <i>, <code>, <pre>, <a>,
    <blockquote>, etc.), converts common Markdown syntax (**bold**, *italic*,
    `code`, ```blocks```, [links](url), # headings, > blockquotes, - lists),
    and escapes stray &, <, > characters without breaking snake_case names.
    """
    placeholders: list[str] = []

    def stash(value: str) -> str:
        token = f"\x00TGPH{len(placeholders)}\x00"
        placeholders.append(value)
        return token

    def replace_fenced(m: re.Match[str]) -> str:
        lang = m.group(1)
        body = html.escape(m.group(2).rstrip("\n"), quote=False)
        if lang:
            return stash(f'<pre><code class="language-{lang}">{body}</code></pre>')
        return stash(f"<pre>{body}</pre>")

    def replace_inline_code(m: re.Match[str]) -> str:
        body = html.escape(m.group(1), quote=False)
        return stash(f"<code>{body}</code>")

    def replace_html_tag(m: re.Match[str]) -> str:
        return stash(m.group(0))

    # 1. Protect fenced and inline code first so their contents stay literal.
    result = _FENCED_CODE_RE.sub(replace_fenced, text)
    result = _INLINE_CODE_RE.sub(replace_inline_code, result)

    # 2. Protect existing Telegram-compatible HTML tags.
    result = _TELEGRAM_ALLOWED_TAG_RE.sub(replace_html_tag, result)

    # 3. Escape remaining &, <, > outside protected tags/code.
    result = _escape_html_preserving_entities(result)

    # 4. Protect Markdown links before emphasis so URLs with * or _ stay intact.
    def replace_md_link(m: re.Match[str]) -> str:
        label = m.group(1)
        url = m.group(2).replace('"', "%22")
        return stash(f'<a href="{url}">{label}</a>')

    result = _MD_LINK_RE.sub(replace_md_link, result)

    # 5. Block-level Markdown constructs.
    result = _format_blockquotes(result)
    result = re.sub(r"^[ \t]*([-*_])\1{2,}[ \t]*$", "────────────────────", result, flags=re.MULTILINE)
    result = re.sub(r"^[ \t]*#{1,6}[ \t]+(.+?)[ \t]*#*$", r"<b>\1</b>", result, flags=re.MULTILINE)
    result = re.sub(r"^([ \t]*)[-*][ \t]+", r"\1• ", result, flags=re.MULTILINE)

    # 6. Inline Markdown emphasis (without touching snake_case or __dunder__ names).
    result = re.sub(r"~~(.+?)~~", r"<s>\1</s>", result)
    result = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", result)
    result = re.sub(r"(?<!\*)\*(?!\s)([^*\n]+?)(?<!\s)\*(?!\*)", r"<i>\1</i>", result)

    # 7. Restore stashed fragments (in reverse order in case of nested stashes).
    for idx in range(len(placeholders) - 1, -1, -1):
        result = result.replace(f"\x00TGPH{idx}\x00", placeholders[idx])

    return result


@dataclass
class Config:
    """Server configuration loaded from environment variables."""

    bot_token: str
    chat_id: str
    base_url: str


def load_config() -> Config:
    """Load configuration from environment variables.

    Reads TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID from the environment
    (loading .env via python-dotenv first).

    Returns:
        Config object with validated values.

    Raises:
        ValueError: If required environment variables are missing or empty.
    """
    # Load .env relative to this file so the server works regardless of the
    # working directory the MCP client launches it from. Fall back to the
    # default cwd-based search if the file-relative .env is not present.
    _env_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    if os.path.isfile(_env_path):
        dotenv.load_dotenv(_env_path)
    else:
        dotenv.load_dotenv()

    bot_token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "")

    missing = []

    if not bot_token or not bot_token.strip():
        missing.append("TELEGRAM_BOT_TOKEN")

    if not chat_id or not chat_id.strip():
        missing.append("TELEGRAM_CHAT_ID")

    if missing:
        names = ", ".join(missing)
        raise ValueError(
            f"Missing required environment variable(s): {names}"
        )

    return Config(
        bot_token=bot_token,
        chat_id=chat_id,
        base_url=f"https://api.telegram.org/bot{bot_token}",
    )


class TelegramClient:
    """Async client wrapping httpx for Telegram Bot API communication."""

    def __init__(self, config: Config):
        self._chat_id = config.chat_id
        self._client = httpx.AsyncClient(base_url=config.base_url, timeout=30.0)

    async def get_me(self) -> dict:
        """Validate bot token by calling /getMe.

        Uses a 10s timeout (stricter than the default 30s).

        Returns:
            The 'result' object from the Telegram API response.

        Raises:
            RuntimeError: On authentication failure (HTTP 401),
                network errors, or unexpected API errors.
        """
        try:
            response = await self._client.get("/getMe", timeout=10.0)
        except httpx.ConnectError as exc:
            raise RuntimeError(
                "Could not connect to Telegram API: connection failed"
            ) from exc
        except httpx.TimeoutException as exc:
            raise RuntimeError(
                "Could not connect to Telegram API: request timed out"
            ) from exc
        except httpx.HTTPError as exc:
            raise RuntimeError(
                f"Could not connect to Telegram API: {exc}"
            ) from exc

        if response.status_code == 401:
            raise RuntimeError("Telegram Bot Token is invalid (HTTP 401)")

        if response.status_code != 200:
            data = response.json() if response.headers.get("content-type", "").startswith("application/json") else {}
            description = data.get("description", "unknown error")
            raise RuntimeError(
                f"Telegram API returned unexpected error {response.status_code}: {description}"
            )

        return response.json().get("result", {})

    async def send_message(self, text: str, reply_markup: dict | None = None) -> dict:
        """Send a richly formatted message to the configured chat.

        Converts Markdown/HTML input to Telegram HTML and sends with
        parse_mode="HTML". Falls back to plain text only if Telegram rejects
        entity parsing (HTTP 400).

        Args:
            text: The message text to send.
            reply_markup: Optional inline keyboard markup dict.

        Returns:
            The 'result' object from the Telegram API response (sent message).

        Raises:
            RuntimeError: On API errors (with status code and description)
                or network errors.
        """
        formatted = format_telegram_html(text)
        payload: dict = {
            "chat_id": self._chat_id,
            "text": formatted,
            "parse_mode": "HTML",
        }
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup

        response = await self._post_send_message(payload)

        if response.status_code == 400:
            data = response.json() if response.headers.get("content-type", "").startswith("application/json") else {}
            description = data.get("description", "")
            if "can't parse entities" in description.lower():
                fallback_payload: dict = {
                    "chat_id": self._chat_id,
                    "text": text,
                }
                if reply_markup is not None:
                    fallback_payload["reply_markup"] = reply_markup
                response = await self._post_send_message(fallback_payload)

        if response.status_code != 200:
            data = response.json() if response.headers.get("content-type", "").startswith("application/json") else {}
            description = data.get("description", "unknown error")
            raise RuntimeError(
                f"Telegram API returned {response.status_code}: {description}"
            )

        return response.json().get("result", {})

    async def _post_send_message(self, payload: dict) -> httpx.Response:
        """Execute POST /sendMessage with standard network error handling."""
        try:
            return await self._client.post("/sendMessage", json=payload)
        except httpx.ConnectError as exc:
            raise RuntimeError(
                "Could not connect to Telegram API: connection failed"
            ) from exc
        except httpx.TimeoutException as exc:
            raise RuntimeError(
                "Could not connect to Telegram API: request timed out"
            ) from exc
        except httpx.HTTPError as exc:
            raise RuntimeError(
                f"Could not connect to Telegram API: {exc}"
            ) from exc

    async def get_updates(self, offset: int, timeout: int, allowed_updates: list[str]) -> list[dict]:
        """Long-poll for updates from Telegram.

        Args:
            offset: Identifier of the first update to be returned.
            timeout: Long-polling timeout in seconds for the Telegram server.
            allowed_updates: List of update types to receive.

        Returns:
            List of update objects from the Telegram API.

        Raises:
            RuntimeError: On API errors (with status code and description)
                or network errors.
        """
        payload = {
            "offset": offset,
            "timeout": timeout,
            "allowed_updates": allowed_updates,
        }

        # Use a client timeout larger than the Telegram long-poll timeout
        # to avoid cutting off Telegram's response prematurely.
        request_timeout = timeout + 5

        try:
            response = await self._client.post(
                "/getUpdates", json=payload, timeout=request_timeout
            )
        except httpx.ConnectError as exc:
            raise RuntimeError(
                "Could not connect to Telegram API: connection failed"
            ) from exc
        except httpx.TimeoutException as exc:
            raise RuntimeError(
                "Could not connect to Telegram API: request timed out"
            ) from exc
        except httpx.HTTPError as exc:
            raise RuntimeError(
                f"Could not connect to Telegram API: {exc}"
            ) from exc

        if response.status_code != 200:
            data = response.json() if response.headers.get("content-type", "").startswith("application/json") else {}
            description = data.get("description", "unknown error")
            raise RuntimeError(
                f"Telegram API returned {response.status_code}: {description}"
            )

        return response.json().get("result", [])

    async def answer_callback_query(self, callback_query_id: str) -> bool:
        """Acknowledge a callback query.

        Args:
            callback_query_id: Unique identifier for the callback query to answer.

        Returns:
            True if the callback query was acknowledged successfully.

        Raises:
            RuntimeError: On API errors (with status code and description)
                or network errors.
        """
        payload = {
            "callback_query_id": callback_query_id,
        }

        try:
            response = await self._client.post("/answerCallbackQuery", json=payload)
        except httpx.ConnectError as exc:
            raise RuntimeError(
                "Could not connect to Telegram API: connection failed"
            ) from exc
        except httpx.TimeoutException as exc:
            raise RuntimeError(
                "Could not connect to Telegram API: request timed out"
            ) from exc
        except httpx.HTTPError as exc:
            raise RuntimeError(
                f"Could not connect to Telegram API: {exc}"
            ) from exc

        if response.status_code != 200:
            data = response.json() if response.headers.get("content-type", "").startswith("application/json") else {}
            description = data.get("description", "unknown error")
            raise RuntimeError(
                f"Telegram API returned {response.status_code}: {description}"
            )

        return response.json().get("result", False)

    async def close(self):
        """Close the underlying httpx client."""
        await self._client.aclose()


def build_inline_keyboard(opciones: list[str]) -> dict:
    """Construct an InlineKeyboardMarkup from a list of option labels.

    Each option becomes a single-button row. The callback_data is the option
    text truncated to 64 bytes (Telegram API limit).

    Args:
        opciones: List of button label strings.

    Returns:
        Dict representing InlineKeyboardMarkup with one button per row.
    """
    return {
        "inline_keyboard": [
            [
                {
                    "text": opt,
                    "callback_data": opt.encode("utf-8")[:64].decode(
                        "utf-8", errors="ignore"
                    ),
                }
            ]
            for opt in opciones
        ]
    }


async def poll_for_callback(
    client: TelegramClient,
    message_id: int,
    timeout_seconds: int,
) -> str:
    """Poll getUpdates for a callback_query matching message_id.

    Uses long-polling with 10s per-request timeout. On API error, waits 2s
    and retries. After 3 consecutive errors, raises RuntimeError.

    Args:
        client: TelegramClient instance to use for API calls.
        message_id: The message_id of the sent inline keyboard message.
        timeout_seconds: Maximum seconds to wait for a callback response.

    Returns:
        The callback_data string from the matching button press.

    Raises:
        TimeoutError: If no matching callback is received within timeout_seconds.
        RuntimeError: After 3 consecutive polling failures.
    """
    offset = 0
    consecutive_errors = 0
    start = time.monotonic()

    while True:
        elapsed = time.monotonic() - start
        if elapsed >= timeout_seconds:
            raise TimeoutError(
                f"No response received within {timeout_seconds} seconds"
            )

        try:
            updates = await client.get_updates(
                offset=offset,
                timeout=10,
                allowed_updates=["callback_query"],
            )
        except RuntimeError:
            consecutive_errors += 1
            if consecutive_errors >= 3:
                raise RuntimeError(
                    "Polling failed: 3 consecutive API errors"
                )
            await asyncio.sleep(2)
            continue

        # Successful response: reset consecutive error counter
        consecutive_errors = 0

        if updates:
            # Advance offset past ALL received updates (matching or not)
            max_update_id = max(u["update_id"] for u in updates)
            offset = max_update_id + 1

            # Filter for matching callback_query
            for update in updates:
                callback_query = update.get("callback_query")
                if callback_query is None:
                    continue
                msg = callback_query.get("message", {})
                if msg.get("message_id") == message_id:
                    # Acknowledge the callback query
                    await client.answer_callback_query(callback_query["id"])
                    return callback_query["data"]


# Module-level TelegramClient instance, initialized at startup.
telegram_client: TelegramClient | None = None


async def _validate_token_background(client: TelegramClient) -> None:
    """Validate the bot token without blocking the MCP initialize handshake.

    The MCP client (e.g. Kiro) enforces a startup timeout on the initialize
    response. Performing a blocking network call (get_me) in lifespan before
    yielding can exceed that timeout on slower networks/first-run Python
    startup, causing a "connection closed: initialize response" failure.
    Running the validation as a background task lets the server respond to
    initialize immediately while still surfacing auth errors to stderr.
    """
    try:
        await client.get_me()
    except RuntimeError as exc:
        print(f"Startup warning (token validation): {exc}", file=sys.stderr)


@asynccontextmanager
async def lifespan(server):
    """Initialize TelegramClient on server start, close on shutdown."""
    global telegram_client

    try:
        config = load_config()
    except ValueError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        sys.exit(1)

    telegram_client = TelegramClient(config)

    # Validate the token in the background so the initialize handshake
    # returns immediately and does not hit the MCP client's startup timeout.
    validation_task = asyncio.create_task(
        _validate_token_background(telegram_client)
    )

    try:
        yield
    finally:
        validation_task.cancel()
        try:
            await validation_task
        except (asyncio.CancelledError, Exception):
            pass
        await telegram_client.close()


mcp = FastMCP("kiro-telegram", lifespan=lifespan)


@mcp.tool()
async def enviar_notificacion(mensaje: str) -> str:
    """Sends a richly formatted notification message to the configured Telegram chat.

    Supports Markdown (**bold**, *italic*, `code`, ```blocks```, [links](url),
    # headings, > quotes, - lists, ~~strike~~) and Telegram HTML tags (<b>, <i>,
    <code>, <pre>, <a>, <blockquote>, <tg-spoiler>) natively. Underscores in
    identifiers and paths (snake_case, __init__.py) are preserved safely.

    Args:
        mensaje: Message text with optional Markdown or Telegram HTML (1-4096 characters)

    Returns:
        Success or error message string.
    """
    # Validate message is not empty or whitespace-only
    if not mensaje or not mensaje.strip():
        return "Error: El mensaje no puede estar vacío"

    # Validate message length
    if len(mensaje) > 4096:
        return "Error: El mensaje excede el límite de 4096 caracteres"

    try:
        await telegram_client.send_message(mensaje)
        return "Mensaje enviado exitosamente"
    except RuntimeError as exc:
        return f"Error: {exc}"


@mcp.tool()
async def solicitar_confirmacion(
    mensaje: str,
    opciones: list[str],
    timeout: int = 300,
) -> str:
    """Sends an interactive confirmation with inline keyboard buttons.

    Blocks until a user presses a button or the timeout elapses. Supports
    Markdown and Telegram HTML formatting natively in `mensaje` (bold, italic,
    code, links, blockquotes, lists); underscores in paths/identifiers are
    preserved safely.

    Args:
        mensaje: Prompt message to display (supports Markdown and Telegram HTML)
        opciones: List of button labels (1-10 items)
        timeout: Seconds to wait for response (10-600, default 300)

    Returns:
        Selected button's callback data, or error message.
    """
    # Validate opciones count
    if len(opciones) < 1 or len(opciones) > 10:
        return "Error: Las opciones deben ser entre 1 y 10"

    # Validate timeout range
    if timeout < 10 or timeout > 600:
        return "Error: El timeout debe estar entre 10 y 600 segundos"

    # Build inline keyboard
    reply_markup = build_inline_keyboard(opciones)

    # Send message with inline keyboard
    try:
        result = await telegram_client.send_message(mensaje, reply_markup=reply_markup)
    except RuntimeError as exc:
        return f"Error: {exc}"

    # Get message_id from sent message
    message_id = result["message_id"]

    # Poll for callback response
    try:
        selected = await poll_for_callback(telegram_client, message_id, timeout)
        return selected
    except TimeoutError:
        return f"Error: No se recibió respuesta en {timeout} segundos"
    except RuntimeError as exc:
        return f"Error: {exc}"


@mcp.tool()
async def solicitar_input_texto(
    mensaje: str,
    timeout: int = 300,
) -> str:
    """Sends a question via Telegram and waits for a free-text reply.

    Blocks until the user sends a text message or the timeout elapses. Supports
    Markdown and Telegram HTML formatting natively in `mensaje` (bold, italic,
    code, links, blockquotes, lists); underscores in paths/identifiers are
    preserved safely.

    Args:
        mensaje: Question or prompt to display, with Markdown or Telegram HTML (1-4096 characters)
        timeout: Seconds to wait for response (10-600, default 300)

    Returns:
        The user's text reply, or error message.
    """
    if not mensaje or not mensaje.strip():
        return "Error: El mensaje no puede estar vacío"

    if len(mensaje) > 4096:
        return "Error: El mensaje excede el límite de 4096 caracteres"

    if timeout < 10 or timeout > 600:
        return "Error: El timeout debe estar entre 10 y 600 segundos"

    # Send the question
    try:
        await telegram_client.send_message(mensaje)
    except RuntimeError as exc:
        return f"Error: {exc}"

    # Poll for a text message reply
    try:
        reply = await poll_for_text_reply(telegram_client, timeout)
        return reply
    except TimeoutError:
        return f"Error: No se recibió respuesta en {timeout} segundos"
    except RuntimeError as exc:
        return f"Error: {exc}"


async def poll_for_text_reply(
    client: TelegramClient,
    timeout_seconds: int,
) -> str:
    """Poll getUpdates for a text message from the configured chat.

    Uses long-polling with 10s per-request timeout. On API error, waits 2s
    and retries. After 3 consecutive errors, raises RuntimeError.

    Args:
        client: TelegramClient instance to use for API calls.
        timeout_seconds: Maximum seconds to wait for a text reply.

    Returns:
        The text content of the user's reply message.

    Raises:
        TimeoutError: If no text message is received within timeout_seconds.
        RuntimeError: After 3 consecutive polling failures.
    """
    offset = 0
    consecutive_errors = 0
    start = time.monotonic()

    while True:
        elapsed = time.monotonic() - start
        if elapsed >= timeout_seconds:
            raise TimeoutError(
                f"No response received within {timeout_seconds} seconds"
            )

        try:
            updates = await client.get_updates(
                offset=offset,
                timeout=10,
                allowed_updates=["message"],
            )
        except RuntimeError:
            consecutive_errors += 1
            if consecutive_errors >= 3:
                raise RuntimeError(
                    "Polling failed: 3 consecutive API errors"
                )
            await asyncio.sleep(2)
            continue

        consecutive_errors = 0

        if updates:
            max_update_id = max(u["update_id"] for u in updates)
            offset = max_update_id + 1

            for update in updates:
                message = update.get("message")
                if message is None:
                    continue
                # Only accept text messages from the configured chat
                chat_id = str(message.get("chat", {}).get("id", ""))
                if chat_id == client._chat_id and message.get("text"):
                    return message["text"]


if __name__ == "__main__":
    mcp.run(transport="stdio")
