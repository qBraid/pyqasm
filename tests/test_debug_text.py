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
Module containing unit tests for the text of a statement in the debug log.

"""

import logging

import openqasm3.ast as qasm3_ast
import pytest

from pyqasm.entrypoint import loads

GATES = (
    'OPENQASM 3.0;\ninclude "stdgates.inc";\nqubit[2] q;\nbit[2] c;\n'
    "h q[0];\nc[0] = measure q[0];\nreset q[1];\n"
)
OPENPULSE = 'OPENQASM 3.0;\ndefcalgrammar "openpulse";\ncal {\n    int i = 1;\n}\n'


@pytest.mark.parametrize(
    "program, logger_name, nodes",
    [
        (
            GATES,
            "pyqasm.visitor",
            [
                qasm3_ast.QubitDeclaration,
                qasm3_ast.QuantumGate,
                qasm3_ast.QuantumMeasurementStatement,
                qasm3_ast.QuantumReset,
            ],
        ),
        (OPENPULSE, "pyqasm.pulse.visitor", [qasm3_ast.ClassicalDeclaration]),
    ],
    ids=["gates", "openpulse"],
)
def test_statement_text_is_built_only_for_the_debug_log(
    program, logger_name, nodes, monkeypatch, caplog
):
    """Test that validate() writes a statement out when the debug log is on, and only then."""
    quiet, verbose = loads(program), loads(program)
    built = []
    for node in nodes:
        monkeypatch.setattr(node, "__repr__", lambda self: built.append(type(self)) or "")

    quiet.validate()
    assert not built

    caplog.set_level(logging.DEBUG, logger=logger_name)
    verbose.validate()
    assert set(built) == set(nodes)
