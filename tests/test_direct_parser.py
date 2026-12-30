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
Module containing unit tests for the direct parser: whatever the program, the outcome is the one
``openqasm3.parse`` gives, and an ordinary circuit does not go through it.

"""

import sys
import time

import openqasm3
import pytest

import pyqasm
from pyqasm.entrypoint import _DIRECT_PARSER_VERSIONS, _PARSE_KWARGS, _parse

if openqasm3.__version__ not in _DIRECT_PARSER_VERSIONS:
    pytest.skip("pyqasm does not read this openqasm3 release directly", allow_module_level=True)

# imported only now, since another release may not have the names it needs
from pyqasm import _direct_parser  # pylint: disable=wrong-import-position

HEADER = 'OPENQASM 3.0;\ninclude "stdgates.inc";\nqubit[4] q;\nbit[4] c;\n'
RUN = "h q[0];\ncx q[0], q[1];\nrz(pi/2) q[2];\n"
HEADERS = {
    "qasm3": HEADER,
    "qasm2": "OPENQASM 2.0;\nqreg q[4];\n",
    "after a run": HEADER + RUN,
    "no header": "",
}

# plain lines, read without the ANTLR parser
PLAIN = {
    "gates": "h q[0];\ncx q[0], q[1];\nccx q[0],q[1] , q[2];\nU(0.1, 0.2, 0.3) q[3];",
    "whole registers and hardware qubits": "h q;\ncx q, r;\nx $0;\ncx $1, q[0];",
    "measure, reset and barrier": (
        "measure q[0];\nmeasure q[0] -> c[0];\nc[0] = measure q[0];\nc = measure q;\n"
        "reset q[0];\nreset q;\nbarrier q[0], q[1];\nbarrier q;"
    ),
    "numbers": "rx(0.5) q[0];\nrx(.5) q;\nrx(5.) q;\nrx(1e-3) q;\nrx(1.5E+3) q;\nrx(7) q[0];",
    "float text": "rx(0.1000000000000000055511151231257827) q[0];\nrx(1e400) q[0];\nrx(-0.0) q[0];",
    "arithmetic": (
        "rx(pi/2) q[0];\nrx(-pi/4) q[0];\nrx(3*pi/8) q[0];\nrx(a-b*c+d/e-f) q[0];\n"
        "rx(-a*-b) q[0];\nrx( a - - b ) q[0];\nu3(pi/2, -theta , 2*a+1) q[0];"
    ),
    "white space": "\th q[0];\n  cx\tq ,\tr ; \nrx (0.5)q[0];\nrx( 0.5 )\tq[0];\n\n   \nh q[0];",
    "comments": "h q[0]; // x q[0];\n// h q[1];\nh q[1];//\nh q[2]; // }",
    "carriage returns": "h q[0];\r\nrx(pi/2) q[1];\r\n\r\nh q[2]; // a\r\nh q[3];\r",
    "white space around signs": "rx(  -  1,  2 -  - .5 , a *\t-7 ) q;\nrx(\t- pi\t/ 2) q[0];",
    "unicode names": "é q[0];\nrx(θ) λ[0];\n门 量子[1];",
    "leading zeros and long indices": f"h q[007];\nh q[{'9' * 50}];",
    "gate definition before": "gate g a, b {\nh a;\ncx a, b;\n}\nh q[0];\nh q[1];",
    "block comment before": "/* http://x */\nh q[0];\nh q[1];",
    "single line under an if": "if (c[0])\nx q[0];\nint a;\nh q[0];\nh q[1];",
}

# lines that only look plain, or programs where one wrong step moves or hides an error
TRAPS = {
    "gate body": f"gate g a, b {{\nh a;\ncx a, b;\nh b;\n}}\n{RUN}",
    "gate body, brace on its own line": f"gate g a\n{{\nh a;\nh a;\n}}\n{RUN}",
    "def body": f"def f(qubit a) -> bit {{\nh a;\nx a;\nreturn measure a;\n}}\n{RUN}",
    "if and else": f"if (c[0]) {{\n{RUN}}} else {{\n{RUN}}}\n{RUN}",
    "if without braces": f"if (c[0])\n{RUN}if (c[0]) x q[0];\n{RUN}",
    "for and while": f"for int i in [0:3] {{\n{RUN}}}\nwhile (true) {{\n{RUN}}}\n{RUN}",
    "switch": f"int i = 1;\nswitch (i) {{\ncase 1 {{\n{RUN}}}\ndefault {{\n{RUN}}}\n}}\n{RUN}",
    "box and scope": f"box {{\n{RUN}}}\n{{\n{RUN}}}\n{RUN}",
    "cal and defcal": f"cal {{\n{RUN}}}\ndefcal x $0 {{\n{RUN}}}\n{RUN}",
    "block comment": f"/* a\n{RUN}*/\n{RUN}h q[0]; /* b\n{RUN}*/ {RUN}",
    "block comment never closed": f"{RUN}x q[3]; /*\n{RUN}",
    "brace in a block comment": f"/* {{ */\n{RUN}/* }} */\n{RUN}",
    "string never closed": f'{RUN}include "a\n{RUN}',
    "pragma": f"#pragma x\n{RUN}pragma y;\n{RUN}pragma {{\n{RUN}",
    "annotation": f"@bind\n{RUN}@bind x;\n{RUN}@a.b {{\n{RUN}@c }}\n{RUN}",
    "annotation at the end": f"{RUN}@bind x;\n",
    "continued from the line before": f"{RUN}rx(\n0.5)\n{RUN}",
    "continued from a gate name": f"{RUN}cx\nq[0], q[1];\n{RUN}",
    "missing semicolon": f"{RUN}x q[0]\n{RUN}",
    "missing semicolon after a declaration": f"int a\n{RUN}",
    "assignment left open": f"{RUN}c[0] =\nmeasure q[0];\n{RUN}",
    "brace never closed": f"gate g a {{\n{RUN}",
    "brace never opened": f"{RUN}}}\n{RUN}",
    "braces that cancel out": f"{RUN}}}\n{RUN}{{\n{RUN}",
    "several statements on a line": f"h q[0]; x q[1];\n{RUN}h q[0]; cx q[0],\nq[1];\n{RUN}",
    "form feed": f"{RUN}\f\n{RUN}h q[0];\f\n{RUN}",
    "carriage return alone": f"{RUN}h q[0]; // a\rx q[1];\n{RUN}",
    "carriage return inside a statement": f"{RUN}h\rq[0];\n{RUN}",
    "line separator": f"{RUN}h q[0];\u2028\n{RUN}",
    "keywords as gate names": f"{RUN}gphase(pi) q[0];\nnop q[0];\n{RUN}",
    "keyword as gate name": f"{RUN}bit q[0];\n{RUN}",
    "keyword as register": f"{RUN}h measure[0];\n{RUN}",
    "keyword as angle": f"{RUN}rx(true) q[0];\n{RUN}",
    "gphase": f"gphase(pi);\n{RUN}gphase(pi/2) q[0];\n{RUN}gphase;\n{RUN}",
    "other gate operands": (
        f"{RUN}h q[0:2];\nh q[-1];\nh q[i+1];\nh q[{{0, 1}}];\nh q[0][1];\nh q[ 0 ];\n{RUN}"
    ),
    "modifiers": f"{RUN}ctrl @ x q[0], q[1];\ninv @ s q[0];\npow(2) @ x q[0];\n{RUN}",
    "durations": f"{RUN}delay[100ns] q[0];\nx[2dt] q[0];\nrx(2ns) q[0];\nrx(2 im) q[0];\n{RUN}",
    "other angles": (
        f"{RUN}rx(2**3) q;\nrx((1+2)*3) q;\nrx(sin(pi)) q;\nrx(+1) q;\nrx(1_0) q;\n{RUN}"
    ),
    "no angles": f"{RUN}rx() q[0];\n{RUN}",
    "trailing commas": f"{RUN}rx(1,) q[0];\ncx q[0], q[1],;\n{RUN}",
    "comment inside an angle": f"{RUN}rx(1//2) q[0];\n{RUN}",
    "two targets": f"{RUN}c[0] = measure q[0] -> c[1];\n{RUN}",
    "measure two qubits": f"{RUN}measure q[0], q[1];\n{RUN}",
    "reset two qubits": f"{RUN}reset q[0], q[1];\n{RUN}",
    "call with a target": f"{RUN}f q[0] -> c[0];\nc[0] = f q[0];\n{RUN}",
    "hexadecimal index": f"{RUN}h q[0x1];\n{RUN}",
    "integer too long for Python": f"{RUN}h q[{'9' * 5000}];\n{RUN}",
    "angle too long to build directly": f"{RUN}rx({'+'.join(['pi'] * 60)}) q[0];\n{RUN}",
    "digits that are not ASCII": f"{RUN}h q[٣];\n{RUN}",
    "character no token has": f"{RUN}h q[0]?;\n{RUN}",
    "character Python takes for a letter": f"{RUN}²x q;\n{RUN}",
    "the same before a qubit": f"{RUN}x ²q;\n{RUN}reset ²q[0];\n{RUN}barrier q, ²q;\n{RUN}",
    "the same before a bit": f"{RUN}measure q -> ²c;\n{RUN}²c = measure ²q;\n{RUN}",
    "the same in an angle": f"{RUN}rx(²pi) q;\n{RUN}",
    "the same inside a name": f"{RUN}x q²;\n{RUN}x²y q;\n{RUN}",
    "misplaced break": f"{RUN}break;\n{RUN}",
    "misplaced include": f'if (true) {{ include "a.inc"; }}\n{RUN}',
}


def describe(node):
    """Describe a tree with every attribute of every node, spans and annotations included."""
    if isinstance(node, (openqasm3.ast.QASMNode, openqasm3.ast.Span)):
        return type(node), {name: describe(value) for name, value in vars(node).items()}
    if isinstance(node, (list, tuple)):
        return type(node), [describe(value) for value in node]
    return type(node), repr(node)


def outcome(parse_function, program, capsys):
    """Describe the tree or the error a parser gives, and what it prints."""
    try:
        result = describe(parse_function(program))
    except Exception as err:  # pylint: disable=broad-exception-caught
        token = getattr((getattr(err.__cause__, "args", None) or [None])[0], "offendingToken", None)
        place = (token.line, token.column, token.text) if token else None
        result = type(err), str(err), vars(err), type(err.__cause__), place
    return result, capsys.readouterr()


def openqasm3_parse(program):
    """Parse with openqasm3 the way pyqasm does."""
    return openqasm3.parse(program, **_PARSE_KWARGS)


@pytest.mark.parametrize("header", HEADERS.values(), ids=HEADERS)
@pytest.mark.parametrize("body", PLAIN.values(), ids=PLAIN)
def test_plain_lines_are_read_directly(header, body, capsys, monkeypatch):
    """Test that plain lines give the same tree without a call to openqasm3.parse."""
    program = header + body
    expected = outcome(openqasm3_parse, program, capsys)
    monkeypatch.setattr(openqasm3, "parse", None)
    assert outcome(_parse, program, capsys) == expected


@pytest.mark.parametrize("header", HEADERS.values(), ids=HEADERS)
@pytest.mark.parametrize("body", TRAPS.values(), ids=TRAPS)
def test_traps_give_the_same_tree_or_error(header, body, capsys):
    """Test that a line in a place where it is not a plain statement is not read as one."""
    program = header + body
    assert outcome(_parse, program, capsys) == outcome(openqasm3_parse, program, capsys)


def test_every_way_to_cut_a_program(capsys):
    """Test a program that ends too early, at each of its characters."""
    program = f"{HEADER}{RUN}gate g a {{\nh a;\nh a;\n}}\n{RUN}c[0] = measure q[0];\nh q[0]; // a\n"
    for end in range(len(program)):
        text = program[:end]
        assert outcome(_parse, text, capsys) == outcome(openqasm3_parse, text, capsys), text


def test_version_too_long_for_python(capsys):
    """Test that openqasm3's own scan of the version number still raises its error."""
    program = f"OPENQASM {'1' * 4301};\nqubit q;\n{RUN}"
    assert outcome(_parse, program, capsys) == outcome(openqasm3_parse, program, capsys)


@pytest.mark.parametrize(
    "line",
    [
        "rx({}-1) q;",
        "rx(1{}-1) q;",
        "rx(1,{}",
        "x{}!",
        "x q{}!",
        "x q,{}q!",
        "measure q{}!",
        "c{}= measure",
        "x q; //{}",
        "{}x q;",
    ],
)
def test_time_is_linear_in_the_spaces_of_a_line(line):
    """Test that a line with 20,000 spaces is read at once; quadratic time is over ten seconds."""
    text = line.format(" " * 20_000)
    start = time.process_time()
    match = _direct_parser._match_line(text)
    if match:
        _direct_parser._read_line(match, 1, 0)
    assert time.process_time() - start < 1


def test_long_names_are_not_kept():
    """Test that the cache of names does not hold on to a long one."""
    kept = _direct_parser._is_identifier.cache_info().currsize
    program = HEADER + "".join(f"{'a' * 1000}{i} q[0];\n" for i in range(3))
    assert len(_parse(program).statements) == 6
    assert _direct_parser._is_identifier.cache_info().currsize <= kept + 2


def test_no_node_is_shared():
    """Test that two equal lines have nodes of their own, since later passes change them."""
    seen = set()

    def visit(node):
        if isinstance(node, (openqasm3.ast.QASMNode, openqasm3.ast.Span, list)):
            assert id(node) not in seen
            seen.add(id(node))
            for value in node if isinstance(node, list) else vars(node).values():
                visit(value)

    tree = _parse(HEADER + "rz(-pi/2) q[0];\nc[0] = measure q[0];\nbarrier q;\nreset q[0];\n" * 3)
    visit(tree)


def test_first_line_of_a_run_is_compared(monkeypatch):
    """Test that a run is not used if openqasm3 builds its first line in another way."""
    program = HEADER + RUN
    expected = describe(openqasm3_parse(program))
    differs = not _direct_parser._NAMES_COUNT_FROM_START
    monkeypatch.setattr(_direct_parser, "_NAMES_COUNT_FROM_START", differs)
    assert _direct_parser.parse_directly(program) is None
    assert describe(_parse(program)) == expected


def test_every_run_must_be_found(capsys):
    """Test a run in a body that looks like the top level, since a pragma closes a brace."""
    program = f"{HEADER}pragma }}\nif (true) {{\n{RUN}}}\npragma {{\n"
    assert outcome(_parse, program, capsys) == outcome(openqasm3_parse, program, capsys)


def test_long_angle_reaches_the_recursion_limit():
    """Test that an angle openqasm3 cannot read is not read here either."""
    program = f"{HEADER}{RUN}rx({'+'.join(['1'] * 500)}) q[0];\n"
    for parse_function in (openqasm3_parse, _parse):
        with pytest.raises(RecursionError):
            parse_function(program)


def test_other_openqasm3_releases_do_not_use_the_direct_parser(monkeypatch):
    """Test that a release nobody has tested needs none of the internal names."""
    monkeypatch.setattr(openqasm3, "__version__", "1.99.0")
    monkeypatch.setitem(sys.modules, "pyqasm._direct_parser", None)  # an import of it fails
    module = pyqasm.loads(HEADER + RUN)
    assert len(module.original_program.statements) == 6


def test_loads_reads_plain_lines_directly(monkeypatch):
    """Test that loads() of an ordinary circuit does not call openqasm3.parse."""
    monkeypatch.setattr(openqasm3, "parse", None)
    module = pyqasm.loads(HEADER + RUN)
    assert pyqasm.dumps(module).endswith("h q[0];\ncx q[0], q[1];\nrz(pi / 2) q[2];\n")
