from unittest.mock import AsyncMock, MagicMock

from app.service import parsing_service


async def test_parse_pdf_returns_markdown_not_plain_text(monkeypatch):
    result = MagicMock()
    result.aget_markdown = AsyncMock(return_value="# Title\n\nBody")
    result.aget_text = AsyncMock(return_value="Title Body")
    client = MagicMock()
    client.aparse = AsyncMock(return_value=result)
    client.aclient.aclose = AsyncMock()
    monkeypatch.setattr(parsing_service, "_new_llamaparse_client", lambda: client)

    text = await parsing_service.ParsingService.parse(
        b"%PDF-", "application/pdf", filename="a.pdf"
    )

    assert text == "# Title\n\nBody"
    client.aclient.aclose.assert_awaited_once()
