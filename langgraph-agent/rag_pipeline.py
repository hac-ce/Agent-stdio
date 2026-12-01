"""Markdown parsing and token-budget chunking using maintained libraries."""

from langchain_text_splitters import RecursiveCharacterTextSplitter
from markdown_it import MarkdownIt


def markdown_blocks(text: str) -> list[str]:
    """Use markdown-it tokens so every table row retains its column labels."""
    tokens = MarkdownIt("commonmark").enable("table").parse(text)
    headings: dict[int, str] = {}
    blocks: list[str] = []
    table_columns: list[str] = []

    def context() -> str:
        return " / ".join(headings.values())

    def append(content: str) -> None:
        if content.strip():
            blocks.append("\n".join(part for part in (context(), content.strip()) if part))

    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token.type == "heading_open" and index + 1 < len(tokens):
            level = int(token.tag[1:])
            headings = {key: value for key, value in headings.items() if key < level}
            headings[level] = tokens[index + 1].content.strip()
        elif token.type in {"paragraph_open", "fence", "code_block"}:
            if token.type == "paragraph_open" and index + 1 < len(tokens):
                append(tokens[index + 1].content)
            else:
                append(token.content)
        elif token.type == "table_open":
            table_columns = []
        elif token.type == "tr_open":
            cells: list[str] = []
            header = False
            cursor = index + 1
            while cursor < len(tokens) and tokens[cursor].type != "tr_close":
                if tokens[cursor].type == "th_open":
                    header = True
                if tokens[cursor].type == "inline":
                    cells.append(tokens[cursor].content.strip())
                cursor += 1
            if header:
                table_columns = cells
            elif cells:
                append(" | ".join(f"{table_columns[pos]}: {cell}" if pos < len(table_columns)
                                  else cell for pos, cell in enumerate(cells)))
            index = cursor
        index += 1
    return blocks


def chunk_document(name: str, text: str, tokenizer=None, *, token_chunk_size: int = 120) -> list[str]:
    """Split parsed blocks with LangChain's recursive text splitter."""
    if tokenizer is None:
        splitter = RecursiveCharacterTextSplitter(chunk_size=900, chunk_overlap=120)
    else:
        length = lambda value: len(tokenizer.encode(value, add_special_tokens=False).ids)
        splitter = RecursiveCharacterTextSplitter(
            chunk_size=token_chunk_size, chunk_overlap=min(20, token_chunk_size // 4), length_function=length,
            separators=["\n\n", "\n", " ", ""],
        )
    blocks = markdown_blocks(text) if name.lower().endswith(".md") else [text]
    return [piece for block in blocks for piece in splitter.split_text(block) if piece.strip()]
