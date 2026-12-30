"""GraphQL Lexer"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, NamedTuple

from ..error import GraphQLSyntaxError
from .ast import Token
from .block_string import dedent_block_string_lines
from .character_classes import is_digit, is_name_start
from .token_kind import TokenKind

if TYPE_CHECKING:
    from .source import Source

__all__ = ["Lexer", "is_punctuator_token_kind"]

# NameContinue is ASCII letters, digits and underscore only
_re_name_continue = re.compile("[0-9A-Z_a-z]*")

# Characters on the same line that are not surrogates
_re_comment_characters = re.compile(r"[^\n\r\ud800-\udfff]+")

# A character on the same line that is not a surrogate, and all such characters
# following it up to the next quote or backslash, which may need special handling
_re_string_characters = re.compile(r"""[^\n\r\ud800-\udfff][^\n\r"\\\ud800-\udfff]*""")


class EscapeSequence(NamedTuple):
    """The string value and lexed size of an escape sequence."""

    value: str
    size: int


class Lexer:
    """GraphQL Lexer

    A Lexer is a stateful stream generator in that every time it is advanced, it returns
    the next token in the Source. Assuming the source lexes, the final Token emitted by
    the lexer will be of kind EOF, after which the lexer will repeatedly return the same
    EOF token whenever called.

    Given a Source object, creates a Lexer for that source.

    :param source: Source document used to derive error locations.

    >>> from graphql.language import Lexer, Source, TokenKind
    >>> lexer = Lexer(Source('{ hello }'))
    >>> lexer.token.kind
    <TokenKind.SOF: '<SOF>'>
    >>> lexer.advance().kind
    <TokenKind.BRACE_L: '{'>
    >>> lexer.advance().value
    'hello'
    >>> lexer.advance().kind
    <TokenKind.BRACE_R: '}'>
    """

    source: Source
    """Source document used to derive error locations."""
    last_token: Token
    """Most recent non-ignored token returned by the lexer."""
    token: Token
    """Current non-ignored token at the lexer cursor."""
    line: int
    """The (1-indexed) line containing the current token."""
    line_start: int
    """Character offset where the current line starts."""
    _max_tokens: int | None
    _comment_budget: int | None
    _max_comments: int | None
    _comment_count: int

    def __init__(self, source: Source) -> None:
        """Given a Source object, initialize a Lexer for that source."""
        self.source = source
        self.token = self.last_token = Token(TokenKind.SOF, 0, 0, 0, 0)
        self.line, self.line_start = 1, 0
        self._max_tokens = self._comment_budget = self._max_comments = None
        self._comment_count = 0

    def advance(self) -> Token:
        """Advance the token stream to the next non-ignored token.

        :returns: The next non-ignored token.

        >>> from graphql.language import Lexer, Source
        >>> lexer = Lexer(Source('{ hello }'))
        >>> token = lexer.advance()
        >>> token.kind.value
        '{'
        >>> lexer.token is token
        True
        """
        self.last_token = self.token
        token = self.token = self.lookahead()
        return token

    def lookahead(self) -> Token:
        """Look ahead and return the next non-ignored token, but do not change state.

        :returns: The next non-ignored token without advancing the lexer.

        >>> from graphql.language import Lexer, Source
        >>> lexer = Lexer(Source('{ hello }'))
        >>> token = lexer.lookahead()
        >>> token.kind.value
        '{'
        >>> lexer.token.kind.value
        '<SOF>'
        """
        token = self.token
        if token.kind != TokenKind.EOF:
            comments = 0
            while True:
                if token.next:
                    token = token.next
                else:
                    # Read the next token and form a link in the token linked-list.
                    next_token = self.read_next_token(token.end)
                    token.next = next_token
                    next_token.prev = token
                    token = next_token
                if token.kind != TokenKind.COMMENT:
                    break
                # Enforce the token limit of the parser already while skipping a run
                # of comments, so that a comment-padded document is aborted before
                # all of its comments have been read and allocated.
                comments += 1
                budget = self._comment_budget
                if budget is not None and comments > budget:
                    raise GraphQLSyntaxError(
                        self.source,
                        token.start,
                        "Document contains more than"
                        f" {self._max_tokens} tokens. Parsing aborted.",
                    )
        return token

    def print_code_point_at(self, location: int) -> str:
        """Print the code point at the given location.

        Prints the code point (or end of file reference) at a given location in a
        source for use in error messages.

        Printable ASCII is printed quoted, while other points are printed in Unicode
        code point form (ie. U+1234).

        :meta private:
        """
        body = self.source.body
        if location >= len(body):
            return TokenKind.EOF.value
        char = body[location]
        # Printable ASCII
        if "\x20" <= char <= "\x7e":
            return "'\"'" if char == '"' else f"'{char}'"
        # Unicode code point
        point = ord(
            body[location : location + 2]
            .encode("utf-16", "surrogatepass")
            .decode("utf-16")
            if is_supplementary_code_point(body, location)
            else char
        )
        return f"U+{point:04X}"

    def create_token(
        self, kind: TokenKind, start: int, end: int, value: str | None = None
    ) -> Token:
        """Create a token with line and column location information.

        :meta private:
        """
        line = self.line
        col = 1 + start - self.line_start
        return Token(kind, start, end, line, col, value)

    def read_next_token(self, start: int) -> Token:
        """Get the next token from the source starting at the given position.

        This skips over whitespace until it finds the next lexable token, then lexes
        punctuators immediately or calls the appropriate helper function for more
        complicated tokens.

        :meta private:
        """
        body = self.source.body
        body_length = len(body)
        position = start

        while position < body_length:
            char = body[position]  # SourceCharacter

            if char in " \t,\ufeff":
                position += 1
                continue
            if char == "\n":
                position += 1
                self.line += 1
                self.line_start = position
                continue
            if char == "\r":
                if body[position + 1 : position + 2] == "\n":
                    position += 2
                else:
                    position += 1
                self.line += 1
                self.line_start = position
                continue

            if char == "#":
                return self.read_comment(position)

            if char == '"':
                if body[position + 1 : position + 3] == '""':
                    return self.read_block_string(position)
                return self.read_string(position)

            kind = _KIND_FOR_PUNCT.get(char)
            if kind:
                return self.create_token(kind, position, position + 1)

            if is_digit(char) or char == "-":
                return self.read_number(position, char)

            if is_name_start(char):
                return self.read_name(position)

            if char == ".":
                next_char = body[position + 1 : position + 2]
                if next_char == ".":
                    if body[position + 2 : position + 3] == ".":
                        return self.create_token(
                            TokenKind.SPREAD, position, position + 3
                        )
                    raise GraphQLSyntaxError(
                        self.source,
                        position,
                        "Unexpected '..', did you mean '...'?",
                    )
                if is_digit(next_char):
                    end = position + 1
                    while end < body_length and is_digit(body[end]):
                        end += 1
                    digits = body[position + 1 : end]
                    raise GraphQLSyntaxError(
                        self.source,
                        position,
                        f"Invalid number, expected digit before '.'"
                        f", did you mean '0.{digits}'?",
                    )

            message = (
                "Unexpected single quote character ('),"
                ' did you mean to use a double quote (")?'
                if char == "'"
                else (
                    f"Unexpected character: {self.print_code_point_at(position)}."
                    if is_unicode_scalar_value(char)
                    or is_supplementary_code_point(body, position)
                    else f"Invalid character: {self.print_code_point_at(position)}."
                )
            )

            raise GraphQLSyntaxError(self.source, position, message)

        return self.create_token(TokenKind.EOF, body_length, body_length)

    def read_comment(self, start: int) -> Token:
        """Read a comment token from the source file.

        ::

            Comment :: # CommentChar* [lookahead != CommentChar]

            CommentChar :: SourceCharacter but not LineTerminator

        :meta private:
        """
        max_comments = self._max_comments
        if max_comments is not None:
            comment_count = self._comment_count + 1
            if comment_count > max_comments:
                raise GraphQLSyntaxError(
                    self.source,
                    start,
                    f"Document contains more than {max_comments} comments."
                    " Parsing aborted.",
                )
            self._comment_count = comment_count

        body = self.source.body
        body_length = len(body)

        position = start + 1
        while position < body_length:
            char = body[position]
            if char in "\r\n":
                break
            match = _re_comment_characters.match(body, position)
            if match:
                position = match.end()
            elif is_supplementary_code_point(body, position):
                position += 2
            else:
                break  # pragma: no cover

        return self.create_token(
            TokenKind.COMMENT,
            start,
            position,
            body[start + 1 : position],
        )

    def read_number(self, start: int, first_char: str) -> Token:
        """Read a number token from the source file.

        This can be either a FloatValue or an IntValue,
        depending on whether a FractionalPart or ExponentPart is encountered.

        ::

            IntValue :: IntegerPart [lookahead != {Digit, `.`, NameStart}]

            IntegerPart ::
              - NegativeSign? 0
              - NegativeSign? NonZeroDigit Digit*

            NegativeSign :: -

            NonZeroDigit :: Digit but not `0`

            FloatValue ::
              - IntegerPart FractionalPart ExponentPart
                [lookahead != {Digit, `.`, NameStart}]
              - IntegerPart FractionalPart [lookahead != {Digit, `.`, NameStart}]
              - IntegerPart ExponentPart [lookahead != {Digit, `.`, NameStart}]

            FractionalPart :: . Digit+

            ExponentPart :: ExponentIndicator Sign? Digit+

            ExponentIndicator :: one of `e` `E`

            Sign :: one of + -

        :meta private:
        """
        body = self.source.body
        position = start
        char = first_char
        is_float = False

        if char == "-":
            position += 1
            char = body[position : position + 1]
        if char == "0":
            position += 1
            char = body[position : position + 1]
            if is_digit(char):
                raise GraphQLSyntaxError(
                    self.source,
                    position,
                    "Invalid number, unexpected digit after 0:"
                    f" {self.print_code_point_at(position)}.",
                )
        else:
            position = self.read_digits(position, char)
            char = body[position : position + 1]
        if char == ".":
            is_float = True
            position += 1
            char = body[position : position + 1]
            position = self.read_digits(position, char)
            char = body[position : position + 1]
        if char and char in "Ee":
            is_float = True
            position += 1
            char = body[position : position + 1]
            if char and char in "+-":
                position += 1
                char = body[position : position + 1]
            position = self.read_digits(position, char)
            char = body[position : position + 1]

        # Numbers cannot be followed by . or NameStart
        if char and (char == "." or is_name_start(char)):
            raise GraphQLSyntaxError(
                self.source,
                position,
                "Invalid number, expected digit but got:"
                f" {self.print_code_point_at(position)}.",
            )

        return self.create_token(
            TokenKind.FLOAT if is_float else TokenKind.INT,
            start,
            position,
            body[start:position],
        )

    def read_digits(self, start: int, first_char: str) -> int:
        """Return the new position in the source after reading one or more digits.

        :meta private:
        """
        if not is_digit(first_char):
            raise GraphQLSyntaxError(
                self.source,
                start,
                "Invalid number, expected digit but got:"
                f" {self.print_code_point_at(start)}.",
            )

        body = self.source.body
        body_length = len(body)
        position = start + 1
        while position < body_length and is_digit(body[position]):
            position += 1
        return position

    def read_string(self, start: int) -> Token:
        r"""Read a single-quote string token from the source file.

        ::

            StringValue ::
              - `""` [lookahead != `"`]
              - `"` StringCharacter+ `"`

            StringCharacter ::
              - SourceCharacter but not `"` or `\` or LineTerminator
              - `\u` EscapedUnicode
              - `\` EscapedCharacter

            EscapedUnicode ::
              - `{` HexDigit+ `}`
              - HexDigit HexDigit HexDigit HexDigit

            EscapedCharacter :: one of `"` `\` `/` `b` `f` `n` `r` `t`

        :meta private:
        """
        body = self.source.body
        body_length = len(body)
        position = start + 1
        chunk_start = position
        value: list[str] = []
        append = value.append

        while position < body_length:
            char = body[position]

            if char == '"':
                append(body[chunk_start:position])
                return self.create_token(
                    TokenKind.STRING,
                    start,
                    position + 1,
                    "".join(value),
                )

            if char == "\\":
                append(body[chunk_start:position])
                escape = (
                    (
                        self.read_escaped_unicode_variable_width(position)
                        if body[position + 2 : position + 3] == "{"
                        else self.read_escaped_unicode_fixed_width(position)
                    )
                    if body[position + 1 : position + 2] == "u"
                    else self.read_escaped_character(position)
                )
                append(escape.value)
                position += escape.size
                chunk_start = position
                continue

            if char in "\r\n":
                break

            match = _re_string_characters.match(body, position)
            if match:
                position = match.end()
            elif is_supplementary_code_point(body, position):
                position += 2
            else:
                raise GraphQLSyntaxError(
                    self.source,
                    position,
                    "Invalid character within String:"
                    f" {self.print_code_point_at(position)}.",
                )

        raise GraphQLSyntaxError(self.source, position, "Unterminated string.")

    def read_escaped_unicode_variable_width(self, position: int) -> EscapeSequence:
        r"""Read a variable-width Unicode escape sequence like ``\u{1F600}``.

        :meta private:
        """
        body = self.source.body
        point = 0
        size = 3
        max_size = len(body) - position
        while size < max_size:
            char = body[position + size]
            size += 1
            if char == "}":
                # Must be at least 5 chars (\u{0}) and encode a Unicode scalar value.
                if size < 5 or not (
                    0 <= point <= 0xD7FF or 0xE000 <= point <= 0x10FFFF
                ):
                    break
                return EscapeSequence(chr(point), size)
            digit = read_hex_digit(char)
            if digit < 0:
                break
            # Python integers are unbounded, so stop growing once out of range.
            if point <= 0x10FFFF:
                point = (point << 4) | digit

        excerpt = body[position : position + min(size, 12)]
        raise GraphQLSyntaxError(
            self.source,
            position,
            f"Invalid Unicode escape sequence: '{excerpt}'.",
        )

    def read_escaped_unicode_fixed_width(self, position: int) -> EscapeSequence:
        r"""Read a fixed-width Unicode escape sequence like ``\u00E9``.

        A surrogate pair of two such escape sequences is read as one character.

        :meta private:
        """
        body = self.source.body
        code = read_16_bit_hex_code(body, position + 2)

        if 0 <= code <= 0xD7FF or 0xE000 <= code <= 0x10FFFF:
            return EscapeSequence(chr(code), 6)

        # GraphQL allows JSON-style surrogate pair escape sequences, but only when
        # a valid pair is formed.
        if 0xD800 <= code <= 0xDBFF and body[position + 6 : position + 8] == "\\u":
            trailing_code = read_16_bit_hex_code(body, position + 8)
            if 0xDC00 <= trailing_code <= 0xDFFF:
                return EscapeSequence(
                    (chr(code) + chr(trailing_code))
                    .encode("utf-16", "surrogatepass")
                    .decode("utf-16"),
                    12,
                )

        raise GraphQLSyntaxError(
            self.source,
            position,
            f"Invalid Unicode escape sequence: '{body[position : position + 6]}'.",
        )

    def read_escaped_character(self, position: int) -> EscapeSequence:
        r"""Read an escaped character.

        =================  ==========  ============================
        Escaped Character  Code Point  Character Name
        =================  ==========  ============================
        ``"``              U+0022      double quote
        ``\``              U+005C      reverse solidus (back slash)
        ``/``              U+002F      solidus (forward slash)
        ``b``              U+0008      backspace
        ``f``              U+000C      form feed
        ``n``              U+000A      line feed (new line)
        ``r``              U+000D      carriage return
        ``t``              U+0009      horizontal tab
        =================  ==========  ============================

        :meta private:
        """
        body = self.source.body
        try:
            value = _ESCAPED_CHARS.get(body[position + 1])
        except IndexError:  # backslash at the end of the body
            value = None
        if value:
            return EscapeSequence(value, 2)
        raise GraphQLSyntaxError(
            self.source,
            position,
            f"Invalid character escape sequence: '{body[position : position + 2]}'.",
        )

    def read_block_string(self, start: int) -> Token:
        r'''Read a block string token from the source file.

        ::

            StringValue ::
              - `"""` BlockStringCharacter* `"""`

            BlockStringCharacter ::
              - SourceCharacter but not `"""` or `\"""`
              - `\"""`

        :meta private:
        '''
        body = self.source.body
        body_length = len(body)
        line_start = self.line_start

        position = start + 3
        chunk_start = position
        # Collect the chunks in a list, because appending to a string is slow in PyPy
        line_chunks: list[str] = []

        block_lines = []
        while position < body_length:
            char = body[position]

            if char == '"' and body[position + 1 : position + 3] == '""':
                line_chunks.append(body[chunk_start:position])
                block_lines.append("".join(line_chunks))

                token = self.create_token(
                    TokenKind.BLOCK_STRING,
                    start,
                    position + 3,
                    # return a string of the lines joined with new lines
                    "\n".join(dedent_block_string_lines(block_lines)),
                )

                self.line += len(block_lines) - 1
                self.line_start = line_start
                return token

            if char == "\\" and body[position + 1 : position + 4] == '"""':
                line_chunks.append(body[chunk_start:position])
                chunk_start = position + 1  # skip only slash
                position += 4
                continue

            if char in "\r\n":
                line_chunks.append(body[chunk_start:position])
                block_lines.append("".join(line_chunks))

                if char == "\r" and body[position + 1 : position + 2] == "\n":
                    position += 2
                else:
                    position += 1

                line_chunks = []
                chunk_start = line_start = position
                continue

            match = _re_string_characters.match(body, position)
            if match:
                position = match.end()
            elif is_supplementary_code_point(body, position):
                position += 2
            else:
                raise GraphQLSyntaxError(
                    self.source,
                    position,
                    "Invalid character within String:"
                    f" {self.print_code_point_at(position)}.",
                )

        raise GraphQLSyntaxError(self.source, position, "Unterminated string.")

    def read_name(self, start: int) -> Token:
        """Read an alphanumeric + underscore name from the source.

        ::

            Name ::
              - NameStart NameContinue* [lookahead != NameContinue]

        :meta private:
        """
        body = self.source.body
        # NameContinue* can match the empty string, so the match is never None
        position = _re_name_continue.match(body, start + 1).end()  # type: ignore[union-attr]

        return self.create_token(TokenKind.NAME, start, position, body[start:position])


_punctuator_token_kinds = frozenset(
    [
        TokenKind.BANG,
        TokenKind.DOLLAR,
        TokenKind.AMP,
        TokenKind.PAREN_L,
        TokenKind.PAREN_R,
        TokenKind.DOT,
        TokenKind.SPREAD,
        TokenKind.COLON,
        TokenKind.EQUALS,
        TokenKind.AT,
        TokenKind.BRACKET_L,
        TokenKind.BRACKET_R,
        TokenKind.BRACE_L,
        TokenKind.PIPE,
        TokenKind.BRACE_R,
    ]
)


def is_punctuator_token_kind(kind: TokenKind) -> bool:
    """Check whether the given token kind corresponds to a punctuator.

    For internal use only.

    :meta private:
    """
    return kind in _punctuator_token_kinds


_KIND_FOR_PUNCT = {
    "!": TokenKind.BANG,
    "$": TokenKind.DOLLAR,
    "&": TokenKind.AMP,
    "(": TokenKind.PAREN_L,
    ")": TokenKind.PAREN_R,
    ":": TokenKind.COLON,
    "=": TokenKind.EQUALS,
    "@": TokenKind.AT,
    "[": TokenKind.BRACKET_L,
    "]": TokenKind.BRACKET_R,
    "{": TokenKind.BRACE_L,
    "}": TokenKind.BRACE_R,
    "|": TokenKind.PIPE,
}


_ESCAPED_CHARS = {
    '"': '"',
    "/": "/",
    "\\": "\\",
    "b": "\b",
    "f": "\f",
    "n": "\n",
    "r": "\r",
    "t": "\t",
}


def read_16_bit_hex_code(body: str, position: int) -> int:
    """Read a 16bit hexadecimal string and return its positive integer value (0-65535).

    Reads four hexadecimal characters and returns the positive integer that 16bit
    hexadecimal string represents. For example, "000f" will return 15, and "dead"
    will return 57005.

    Returns a negative number if any char was not a valid hexadecimal digit.
    """
    # read_hex_digit() returns -1 on error. ORing a negative value with any other
    # value always produces a negative value. An escape sequence truncated at the end
    # of the body raises an IndexError in Python (in GraphQL.js it reads NaN); it is
    # reported with the same negative value, keeping the normal path free of checks.
    try:
        return (
            read_hex_digit(body[position]) << 12
            | read_hex_digit(body[position + 1]) << 8
            | read_hex_digit(body[position + 2]) << 4
            | read_hex_digit(body[position + 3])
        )
    except IndexError:
        return -1


def read_hex_digit(char: str) -> int:
    """Read a hexadecimal character and returns its positive integer value (0-15).

    '0' becomes 0, '9' becomes 9
    'A' becomes 10, 'F' becomes 15
    'a' becomes 10, 'f' becomes 15

    Returns -1 if the provided character code was not a valid hexadecimal digit.
    """
    if "0" <= char <= "9":
        return ord(char) - 48
    if "A" <= char <= "F":
        return ord(char) - 55
    if "a" <= char <= "f":
        return ord(char) - 87
    return -1


def is_unicode_scalar_value(char: str) -> bool:
    """Check whether this is a Unicode scalar value.

    A Unicode scalar value is any Unicode code point except surrogate code
    points. In other words, the inclusive ranges of values 0x0000 to 0xD7FF and
    0xE000 to 0x10FFFF.
    """
    return "\x00" <= char <= "\ud7ff" or "\ue000" <= char <= "\U0010ffff"


def is_supplementary_code_point(body: str, location: int) -> bool:
    """Check whether the current location is a supplementary code point.

    The GraphQL specification defines source text as a sequence of unicode scalar
    values (which Unicode defines to exclude surrogate code points).
    """
    try:
        return (
            "\ud800" <= body[location] <= "\udbff"
            and "\udc00" <= body[location + 1] <= "\udfff"
        )
    except IndexError:
        return False
