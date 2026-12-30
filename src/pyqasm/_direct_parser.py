# Copyright 2025 qBraid
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""
Reads the plain lines of an OpenQASM program without the ANTLR parser.

``openqasm3.parse`` runs an ANTLR parser in pure Python, which costs a fraction of a
millisecond or more per gate. Most lines of an ordinary circuit are one plain statement such as
``cx q[0], q[1];``, whose nodes can be built straight from the text.

A *run* is a series of two or more plain lines with nothing but blank and ``//`` lines in
between. The ANTLR parser reads the first line of each run, and all lines that are not plain. If
it returns that first line as a top-level statement, equal to the one built here down to the
spans, then every later line of the run also starts at the top level, and its statement is built
here. If anything differs or fails, the caller has to give the whole text to ``openqasm3.parse``,
so every error is its own.

One error is not the same. The ANTLR parser recurses to read an expression, and a line built
here needs no recursion. Close to Python's recursion limit, a program can therefore load here
that ``openqasm3.parse`` refuses with a RecursionError. The calls of this module take two frames
of their own, so within those two frames the reverse happens.
"""

from __future__ import annotations

import re
from functools import lru_cache
from typing import NoReturn

import openqasm3
from antlr4.error.ErrorListener import ErrorListener  # type: ignore[import-untyped]
from openqasm3.ast import (
    BinaryExpression,
    BinaryOperator,
    Expression,
    FloatLiteral,
    Identifier,
    IndexedIdentifier,
    IntegerLiteral,
    Pragma,
    Program,
    QuantumBarrier,
    QuantumGate,
    QuantumMeasurement,
    QuantumMeasurementStatement,
    QuantumReset,
    Span,
    Statement,
    UnaryExpression,
    UnaryOperator,
)
from openqasm3.parser import (
    BailErrorStrategy,
    CommonTokenStream,
    InputStream,
    QASMNodeVisitor,
    qasm3Lexer,
    qasm3Parser,
)

# A possessive repeat (`*+`) never gives characters back. Without it, a long line that does not
# match can take quadratic time.
_NAME = r"[^\W\d]\w*+"
_FLOAT = r"(?:[0-9]++\.[0-9]*+|\.[0-9]++)(?:[eE][+-]?[0-9]++)?+|[0-9]++[eE][+-]?[0-9]++"
# One factor and one operand, with a group for each part. In a line they repeat, so there they
# stand without groups: Python 3.11 can raise SystemError for a group in a possessive repeat.
_FACTOR_PARTS = rf"[ \t]*+(-?)[ \t]*+(({_FLOAT})|([0-9]++)|{_NAME})[ \t]*+"
_QUBIT_PARTS = rf"(?:(\$[0-9]++)|({_NAME})(?:\[([0-9]++)\])?)"
_ANGLE_PART = re.compile(rf"{_FACTOR_PARTS}([-+*/,]?)")
_OPERAND = re.compile(_QUBIT_PARTS)
_FACTOR, _QUBIT = (re.sub(r"\((?!\?)", "(?:", parts) for parts in (_FACTOR_PARTS, _QUBIT_PARTS))
_BIT = rf"{_NAME}(?:\[[0-9]++\])?"
_LINE_END = r"[ \t]*+(?P<end>;)[ \t]*+(?://[^\r]*+)?+\r?+"

# `name(angles) qubits;`, which also covers `barrier` and `reset`. The parser builds an
# expression by recursion and can reach Python's limit, so a long one is left to it.
_GATE_LINE = re.compile(
    rf"[ \t]*+(?P<name>{_NAME})[ \t]*+"
    rf"(?:\((?P<angles>{_FACTOR}(?:[-+*/,]{_FACTOR}){{0,30}}+)\)[ \t]*+)?"
    rf"(?P<qubits>{_QUBIT}(?:[ \t]*+,[ \t]*+{_QUBIT})*+){_LINE_END}"
)
# `measure qubit;`, `measure qubit -> bit;` and `bit = measure qubit;`
_MEASURE_LINE = re.compile(
    rf"[ \t]*+(?:(?P<left>{_BIT})[ \t]*+=[ \t]*+)?(?P<measure>measure)(?!\w)[ \t]*+"
    rf"(?P<qubit>{_QUBIT})(?:[ \t]*+->[ \t]*+(?P<right>{_BIT}))?{_LINE_END}"
)
_BLANK_LINE = re.compile(r"[ \t]*+(?://[^\r]*+)?+\r?+")

# openqasm3 before 1.0.2 gives the span of a name in characters from the start of the program,
# and every other span in columns
_NAMES_COUNT_FROM_START = openqasm3.__version__ in ("1.0.0", "1.0.1")


@lru_cache(maxsize=4096)
def _is_identifier(word: str) -> bool:
    """Whether the lexer reads the word as an identifier, rather than as a keyword."""
    lexer = qasm3Lexer(InputStream(word))
    lexer.removeErrorListeners()
    token = lexer.nextToken()
    # the lexer skips a character that starts no token, such as the first one of `²x`
    covers_word = token.start == 0 and token.stop == len(word) - 1
    return token.type == qasm3Lexer.Identifier and covers_word


def _is_name(word: str) -> bool:
    """Whether the word can be read here as a name. A long one cannot: the cache stays small."""
    return len(word) <= 64 and _is_identifier(word)


def _identifier(word: str) -> Identifier:
    """Build an identifier without a span, or raise ValueError if the word is not a name."""
    if not _is_name(word):
        raise ValueError("not a name")
    return Identifier(word)


# openqasm3 gives the name of a gate, and the name in front of an index, the span of its token,
# which ends at the last character of the name. Every other node gets the span of a grammar rule,
# which ends where the last token of the rule starts. A number, or a name without an index, is
# such a rule of one token, so its span starts and ends at one column.


def _read_operands(
    text: str, start: int, end: int, line: int, line_start: int
) -> list[IndexedIdentifier | Identifier]:
    """Build the operands in ``text[start:end]``."""
    operands: list[IndexedIdentifier | Identifier] = []
    for match in _OPERAND.finditer(text, start, end):
        hardware, name, index = match.groups()
        column = match.start()
        identifier = Identifier(hardware) if hardware else _identifier(name)
        if index is None:
            identifier.span = Span(line, column, line, column)
            operands.append(identifier)
            continue
        bracket = column + len(name)
        identifier.span = Span(line, line_start + column, line, line_start + bracket - 1)
        literal = IntegerLiteral(int(index))
        literal.span = Span(line, bracket + 1, line, bracket + 1)
        operand = IndexedIdentifier(identifier, [[literal]])
        operand.span = Span(line, column, line, match.end() - 1)
        operands.append(operand)
    return operands


def _join(lhs: Expression, operator: str, rhs: Expression) -> BinaryExpression:
    """Build the expression ``lhs operator rhs``."""
    node = BinaryExpression(op=BinaryOperator[operator], lhs=lhs, rhs=rhs)
    assert lhs.span is not None and rhs.span is not None
    line = lhs.span.start_line
    node.span = Span(line, lhs.span.start_column, line, rhs.span.end_column)
    return node


def _read_angles(text: str, start: int, end: int, line: int) -> list[Expression]:
    """Build the gate arguments in ``text[start:end]``."""
    angles: list[Expression] = []
    # what waits for its right side: a sum and, binding tighter, a product
    total: tuple[Expression, str] | None = None
    product: tuple[Expression, str] | None = None
    for match in _ANGLE_PART.finditer(text, start, end):
        minus, factor, float_text, int_text, operator = match.groups()
        column = match.start(2)
        node: Expression
        if float_text is not None:
            node = FloatLiteral(float(float_text))
        elif int_text is not None:
            node = IntegerLiteral(int(int_text))
        else:
            node = _identifier(factor)
        node.span = Span(line, column, line, column)
        if minus:
            node = UnaryExpression(UnaryOperator["-"], node)
            node.span = Span(line, match.start(1), line, column)
        if product:
            node = _join(*product, node)
            product = None
        if operator in ("*", "/"):
            product = (node, operator)
            continue
        if total:
            node = _join(*total, node)
            total = None
        if operator in ("+", "-"):
            total = (node, operator)
        else:
            angles.append(node)
    return angles


def _read_gate(match: re.Match[str], line: int, line_start: int) -> Statement:
    """Build the statement on a line that ``_GATE_LINE`` matches."""
    text = match.string
    name = match["name"]
    qubits = _read_operands(text, *match.span("qubits"), line, line_start)
    angles = _read_angles(text, *match.span("angles"), line) if match["angles"] else []
    column = match.start("name")
    statement: Statement
    if name == "barrier" and not angles:
        statement = QuantumBarrier(qubits)  # type: ignore[arg-type]
    elif name == "reset" and not angles and len(qubits) == 1:
        statement = QuantumReset(qubits[0])
    else:
        identifier = _identifier(name)
        start = line_start + column
        identifier.span = Span(line, start, line, start + len(name) - 1)
        statement = QuantumGate([], identifier, angles, qubits)
    statement.span = Span(line, column, line, match.start("end"))
    return statement


def _read_measurement(match: re.Match[str], line: int, line_start: int) -> Statement:
    """Build the statement on a line that ``_MEASURE_LINE`` matches."""
    if match["left"] and match["right"]:
        raise ValueError("a measurement has one target")
    text = match.string
    qubit = _read_operands(text, *match.span("qubit"), line, line_start)[0]
    assert qubit.span is not None
    measurement = QuantumMeasurement(qubit)
    measurement.span = Span(line, match.start("measure"), line, qubit.span.end_column)
    target = None
    if match["left"] or match["right"]:
        side = "left" if match["left"] else "right"
        target = _read_operands(text, *match.span(side), line, line_start)[0]
    statement = QuantumMeasurementStatement(measurement, target)
    column = match.start("left" if match["left"] else "measure")
    statement.span = Span(line, column, line, match.start("end"))
    return statement


def _match_line(text: str) -> re.Match[str] | None:
    """Match a line that has the form of a plain statement.

    The match costs little, so ``_read_runs`` can try every line before anything is parsed.
    ``_read_line`` can still refuse the line.

    Args:
        text (str): The line, without its line feed.

    Returns:
        re.Match[str] | None: The match, or None if the line is not plain.
    """
    if match := _MEASURE_LINE.fullmatch(text):
        return match
    match = _GATE_LINE.fullmatch(text)
    # a declaration such as `qubit q;` has the form of a gate, and often stands next to one
    if match and (match["name"] in ("barrier", "reset") or _is_name(match["name"])):
        return match
    return None


# what `_read_line` takes: the match of the line, its number in the program from 1, and what the
# span of a name adds to its column
_PlainLine = tuple[re.Match[str], int, int]


def _read_line(match: re.Match[str], line: int, line_start: int) -> Statement:
    """Build the statement on a line that ``_match_line`` matched.

    Raises:
        ValueError: If the line is not plain after all. It has a keyword where a name belongs,
            for example, or an integer with more digits than Python reads.
    """
    if match.re is _MEASURE_LINE:
        return _read_measurement(match, line, line_start)
    return _read_gate(match, line, line_start)


def _read_runs(lines: list[str]) -> tuple[list[str], list[list[_PlainLine]]]:
    """Find the runs of plain lines.

    Lines inside braces are passed over, since they are not at the top level. The count of braces
    can be wrong, for example after a brace in a string. That costs time, not correctness, since
    ``_merge`` checks each run.

    Args:
        lines (list[str]): The lines of the program.

    Returns:
        tuple[list[str], list[list[_PlainLine]]]: The lines, without those of a run after its
            first, and the lines of each run.
    """
    rest = list(lines)
    runs: list[list[_PlainLine]] = []
    run_start: int | None = None
    line_start = 0
    depth = 0
    for index, text in enumerate(lines):
        if index and _NAMES_COUNT_FROM_START:
            line_start += len(lines[index - 1]) + 1
        match = _match_line(text) if depth == 0 else None
        if match is not None:
            if run_start is None:
                run_start = index
                runs.append([])
            else:
                rest[index] = " " * len(text) if _NAMES_COUNT_FROM_START else ""
            runs[-1].append((match, index + 1, line_start))
            continue
        if _BLANK_LINE.fullmatch(text):
            continue
        run_start = None
        code = text.partition("//")[0]
        depth += code.count("{") - code.count("}")
    if run_start is not None:
        del rest[run_start + 1 :]  # the program ends with this run
    # a single line is left to the parser, which reads the first line of a run anyway
    return rest, [run for run in runs if len(run) > 1]


def _merge(program: Program, runs: list[list[_PlainLine]]) -> bool:
    """Build the statements of the runs and put them in their place in the program.

    Args:
        program (Program): The program parsed from the text that ``_read_runs`` left.
        runs (list[list[_PlainLine]]): The lines of each run.

    Returns:
        bool: False if the parser did not read the first line of each run as it is read here.

    Raises:
        ValueError: If a line of a run is not plain after all.
    """
    statements: list[Statement | Pragma] = []
    remaining = iter(runs)
    run = next(remaining, None)
    for statement in program.statements:
        statements.append(statement)
        if run is None or statement.span is None:
            continue
        if statement.span.start_line == run[0][1]:
            # unlike ==, repr also covers the spans
            if repr(statement) != repr(_read_line(*run[0])):
                return False
            statements.extend(_read_line(*plain) for plain in run[1:])
            run = next(remaining, None)
    program.statements = statements
    if statements and program.span and statements[-1].span:
        program.span.end_line = statements[-1].span.end_line
        program.span.end_column = statements[-1].span.end_column
    return run is None


class _GiveUp(ErrorListener):
    """Raises on the first error, where the default listener prints it to stderr."""

    # pylint: disable-next=too-many-arguments,too-many-positional-arguments
    def syntaxError(
        self,
        recognizer: object,
        offendingSymbol: object,
        line: int,
        column: int,
        msg: str,
        e: Exception | None,
    ) -> NoReturn:
        raise ValueError(msg)


def _parse_quietly(text: str) -> Program:
    """Parse as ``openqasm3.parse`` does, but print nothing if the text is not valid."""
    lexer = qasm3Lexer(InputStream(text))
    parser = qasm3Parser(CommonTokenStream(lexer))
    for recognizer in (lexer, parser):
        recognizer.removeErrorListeners()
        recognizer.addErrorListener(_GiveUp())
    parser._errHandler = BailErrorStrategy()
    return QASMNodeVisitor().visitProgram(parser.program())


def parse_directly(program: str) -> Program | None:
    """Parse a program that has runs of plain lines.

    Args:
        program (str): The OpenQASM program text.

    Returns:
        Program | None: The tree that ``openqasm3.parse`` builds, spans included, or None if the
            program has no such run, is not valid, or has to be read by ``openqasm3.parse``.
    """
    try:
        rest, runs = _read_runs(program.split("\n"))
        if not runs:
            return None
        if hasattr(openqasm3, "parse_version"):
            openqasm3.parse_version(program)  # raises if the number is too long for Python
        parsed = _parse_quietly("\n".join(rest))
        return parsed if _merge(parsed, runs) else None
    except Exception:  # pylint: disable=broad-exception-caught
        return None
