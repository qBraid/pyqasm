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

A *run* is a series of plain lines with nothing but blank and ``//`` lines in between. The
ANTLR parser reads the first line of each run, and all lines that are not plain. If it returns
that first line as a top-level statement, equal to the one built here down to the spans, then
every later line of the run also starts at the top level. If anything differs or fails, the
caller has to give the whole text to ``openqasm3.parse``, so every error is its own.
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
_FACTOR = rf"[ \t]*+-?+[ \t]*+(?:{_FLOAT}|[0-9]++|{_NAME})[ \t]*+"
_BIT = rf"{_NAME}(?:\[[0-9]++\])?+"
_QUBIT = rf"(?:\$[0-9]++|{_BIT})"
_LINE_END = r"[ \t]*+(?P<end>;)[ \t]*+(?://[^\r]*+)?+\r?+"

# `name(angles) qubits;`, which also covers `barrier` and `reset`. The parser builds an
# expression by recursion and can reach Python's limit, so a long one is left to it.
_GATE_LINE = re.compile(
    rf"[ \t]*+(?P<name>{_NAME})[ \t]*+"
    rf"(?:\((?P<angles>{_FACTOR}(?:[-+*/,]{_FACTOR}){{0,30}}+)\)[ \t]*+)?+"
    rf"(?P<qubits>{_QUBIT}(?:[ \t]*+,[ \t]*+{_QUBIT})*+){_LINE_END}"
)
# `measure qubit;`, `measure qubit -> bit;` and `bit = measure qubit;`
_MEASURE_LINE = re.compile(
    rf"[ \t]*+(?:(?P<left>{_BIT})[ \t]*+=[ \t]*+)?+(?P<measure>measure)(?!\w)[ \t]*+"
    rf"(?P<qubit>{_QUBIT})(?:[ \t]*+->[ \t]*+(?P<right>{_BIT}))?+{_LINE_END}"
)
_BLANK_LINE = re.compile(r"[ \t]*+(?://[^\r]*+)?+\r?+")
_OPERAND = re.compile(rf"(?P<name>\$[0-9]+|{_NAME})(?:\[(?P<index>[0-9]+)\])?")
_ANGLE_PART = re.compile(
    rf"[ \t]*+(?P<minus>-)?+[ \t]*+(?:(?P<float>{_FLOAT})|(?P<int>[0-9]+)|(?P<name>{_NAME}))"
    r"[ \t]*+(?P<operator>[-+*/,]?)"
)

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


def _identifier(word: str) -> Identifier:
    """Build an identifier without a span, or raise ValueError if the word is not one.

    A long word is refused too, so that the cache stays small.
    """
    if word[0] != "$" and (len(word) > 64 or not _is_identifier(word)):
        raise ValueError("not an identifier")
    return Identifier(word)


# The span of a single token ends at its last character. The span of anything larger ends
# where its last token starts, so a node made of one token starts and ends at one column.


def _read_operands(
    text: str, start: int, end: int, line: int, line_start: int
) -> list[IndexedIdentifier | Identifier]:
    """Build the operands in ``text[start:end]``."""
    operands: list[IndexedIdentifier | Identifier] = []
    for match in _OPERAND.finditer(text, start, end):
        name, index = match.groups()
        column = match.start()
        identifier = _identifier(name)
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
        minus, float_text, int_text, name, operator = match.groups()
        node: Expression
        if float_text is not None:
            column = match.start("float")
            node = FloatLiteral(float(float_text))
        elif int_text is not None:
            column = match.start("int")
            node = IntegerLiteral(int(int_text))
        else:
            column = match.start("name")
            node = _identifier(name)
        node.span = Span(line, column, line, column)
        if minus:
            node = UnaryExpression(UnaryOperator["-"], node)
            node.span = Span(line, match.start("minus"), line, column)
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


def _read_line(text: str, line: int, line_start: int) -> Statement | None:
    """Build the statement on a plain line.

    Args:
        text (str): The line, without its line feed.
        line (int): The number of the line in the program, from 1.
        line_start (int): What the span of a name adds to its column.

    Returns:
        Statement | None: The statement, or None if the line is not plain.
    """
    try:
        if match := _MEASURE_LINE.fullmatch(text):
            return _read_measurement(match, line, line_start)
        if match := _GATE_LINE.fullmatch(text):
            return _read_gate(match, line, line_start)
    except ValueError:  # a keyword, or an integer with more digits than Python reads
        pass
    return None


def _read_runs(lines: list[str]) -> tuple[list[str], list[list[Statement]]]:
    """Find the runs of plain lines and build their statements.

    Lines inside braces are passed over, since they are not at the top level. The count of braces
    can be wrong, for example after a brace in a string. That costs time, not correctness, since
    ``_merge`` checks each run.

    Args:
        lines (list[str]): The lines of the program.

    Returns:
        tuple[list[str], list[list[Statement]]]: The lines, without those of a run after its
            first, and the statements of each run.
    """
    rest = list(lines)
    runs: list[list[Statement]] = []
    run_start: int | None = None
    line_start = 0
    depth = 0
    for index, text in enumerate(lines):
        if index and _NAMES_COUNT_FROM_START:
            line_start += len(lines[index - 1]) + 1
        statement = _read_line(text, index + 1, line_start) if depth == 0 else None
        if statement is not None:
            if run_start is None:
                run_start = index
                runs.append([])
            else:
                rest[index] = " " * len(text) if _NAMES_COUNT_FROM_START else ""
            runs[-1].append(statement)
            continue
        if _BLANK_LINE.fullmatch(text):
            continue
        run_start = None
        code = text.partition("//")[0]
        depth += code.count("{") - code.count("}")
    if run_start is not None:
        del rest[run_start + 1 :]  # the program ends with this run
    return rest, runs


def _merge(program: Program, runs: list[list[Statement]]) -> bool:
    """Put the statements of the runs in their place in the program.

    Args:
        program (Program): The program parsed from the text that ``_read_runs`` left.
        runs (list[list[Statement]]): The statements of each run.

    Returns:
        bool: False if the parser did not read the first line of each run as it was read here.
    """
    statements: list[Statement | Pragma] = []
    remaining = iter(runs)
    run = next(remaining, None)
    for statement in program.statements:
        statements.append(statement)
        if run is None or statement.span is None or run[0].span is None:
            continue
        if statement.span.start_line == run[0].span.start_line:
            # unlike ==, repr also covers the spans
            if repr(statement) != repr(run[0]):
                return False
            statements.extend(run[1:])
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
        if not any(len(run) > 1 for run in runs):
            return None
        if hasattr(openqasm3, "parse_version"):
            openqasm3.parse_version(program)  # raises if the number is too long for Python
        parsed = _parse_quietly("\n".join(rest))
        return parsed if _merge(parsed, runs) else None
    except Exception:  # pylint: disable=broad-exception-caught
        return None
