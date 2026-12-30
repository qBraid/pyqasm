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
Module containing unit tests for calculating program depth.

"""

import copyreg
from copy import deepcopy
from enum import Enum

import openqasm3
import pytest
from openqasm3.ast import QuantumGate

from pyqasm.entrypoint import loads
from pyqasm.modules import Qasm3Module


def test_gate_depth():
    qasm3_string = """
    OPENQASM 3;
    include "stdgates.inc";

    gate my_gate_2(p) q {
        ry(p * 2) q;
    }

    gate my_gate(a, b, c) q {
        rx(5 * a) q;
        rz(2 * b / a) q;
        my_gate_2(a) q;
        rx(!a) q; // not a = False
        rx(c) q;
    }

    qubit q;
    int[32] m = 3;
    float[32] n = 6.0;
    bool o = true;
    my_gate(m, n, o) q;
    """
    result = loads(qasm3_string)
    result.unroll()
    assert result.num_qubits == 1
    assert result.num_clbits == 0
    assert result.depth(decompose_native_gates=False) == 5


QASM3_STRING_1 = """
OPENQASM 3;
include "stdgates.inc";

gate my_gate() q {
    h q;
    x q;
}

qubit q;
my_gate() q;
"""

QASM3_STRING_2 = """
OPENQASM 3.0;
include "stdgates.inc";
gate my_gate q1, q2 {
  h q1;
  cx q1, q2;
  h q2;
}
qubit[2] q;
my_gate q[0], q[1];
"""

QASM3_STRING_3 = """
OPENQASM 3.0;
include "stdgates.inc";
gate my_gate q1, q2 { }
qubit[2] q;
my_gate q[0], q[1];
"""


@pytest.mark.parametrize(
    ["input_qasm_str", "first_depth", "second_depth", "num_qubits"],
    [
        (QASM3_STRING_1, 1, 2, 1),
        (QASM3_STRING_2, 1, 3, 2),
        (QASM3_STRING_3, 1, 0, 2),
    ],
)
def test_gate_depth_external_function(input_qasm_str, first_depth, second_depth, num_qubits):
    result = loads(input_qasm_str)
    result.unroll(external_gates=["my_gate"])
    assert result.num_qubits == num_qubits

    for i in range(num_qubits):
        assert result._qubit_depths[("q", i)].num_gates == 1

    assert result.num_clbits == 0
    assert result.depth() == first_depth

    # Check that unrolling with no external_gates flushes the internally stored
    # external gates and influences the depth calculation
    result.unroll()
    assert result.depth() == second_depth


def test_pow_gate_depth():
    qasm3_string = """
    OPENQASM 3;
    include "stdgates.inc";
    qubit q;
    inv @ pow(2) @ pow(4) @ h q;
    pow(-2) @ h q;
    """
    result = loads(qasm3_string)
    result.unroll()
    assert result.num_qubits == 1
    assert result.num_clbits == 0
    assert result.depth() == 10


def test_inv_gate_depth():
    qasm3_string = """
    OPENQASM 3;
    include "stdgates.inc";
    qubit q;
    inv @ h q;
    inv @ y q;
    inv @ rx(0.5) q;
    inv @ s q;

    qubit[2] q2;
    inv @ cx q2;
    inv @ ccx q[0], q2;
    """
    result = loads(qasm3_string)
    result.unroll()
    assert result.num_qubits == 3
    assert result.num_clbits == 0

    # Q(0) ->  H  -> Y -> Rx(-0.5) -> Sdg -> CCX
    # Q2(0)-> CX  -> .....................-> CCX
    # Q2(1)-> CX  -> .....................-> CCX

    assert result.depth() == 5


def test_ctrl_depth():
    qasm3_string = """
    OPENQASM 3;
    include "stdgates.inc";
    qubit[3] q;
    ctrl @ x q[0], q[1]; 
    ctrl @ x q[0], q[2];
    """
    result = loads(qasm3_string)
    result.unroll()
    assert result.depth() == 2


def test_qubit_depth_with_unrelated_measure_op():
    qasm3_string = """
    OPENQASM 3;
    include "stdgates.inc";
    qubit q1;
    qubit[3] q2;
    h q2;
    bit c; 
    c[0] = measure q2[0];
    c[0] = measure q2[1];
    c[0] = measure q2[2];
    // This should affect the depth as measurement will have to wait 
    c[0] = measure q1; 
    """
    result = loads(qasm3_string)
    result.unroll()
    assert result.num_qubits == 4
    assert result.num_clbits == 1
    assert result.depth() == 5


def test_subroutine_depth():
    """Test that multiple function calls are correctly parsed."""
    qasm_str = """OPENQASM 3.0;
    include "stdgates.inc";

    def my_function(int[32] a, qubit q_arg) {
        h q_arg;
        rx (a) q_arg;
        return;
    }
    qubit[3] q;
    my_function(2, q[2]);
    my_function(1, q[1]);
    my_function(0, q[0]);
    """

    result = loads(qasm_str)
    result.unroll()
    assert result.num_clbits == 0
    assert result.num_qubits == 3
    assert result.depth() == 2


def test_depth_with_multi_control():
    qasm3_string = """
    OPENQASM 3;
    include "stdgates.inc";
    qubit[2] q;
    cx q[0], q[1];

    qubit[4] q2;
    ccx q2[0], q2[1], q2[2];

    h q2[0];
    h q2[3];

    cx q2[0], q[0];
    
    """
    result = loads(qasm3_string)
    result.unroll()
    assert result.num_qubits == 6
    assert result.num_clbits == 0
    assert result.depth() == 3


def test_depth_with_no_ops():
    qasm3_string = """
    OPENQASM 3;
    include "stdgates.inc";
    qubit q;
    """
    result = loads(qasm3_string)
    result.unroll()
    assert result.num_qubits == 1
    assert result.num_clbits == 0
    assert result.depth() == 0


def test_after_removing_measurement():
    qasm3_string = """
    OPENQASM 3;
    include "stdgates.inc";
    qubit[3] q;
    h q;
    cx q[0], q[1];
    bit[3] c;
    c = measure q;
    cx q[1], q[2];

    """
    result = loads(qasm3_string)
    result.unroll()
    assert result.num_qubits == 3
    assert result.num_clbits == 3
    assert result.depth() == 4

    result.remove_measurements()

    assert result.depth() == 3


def test_after_removing_barriers():
    qasm3_string = """
    OPENQASM 3;
    include "stdgates.inc";
    qubit[3] q;
    h q;
    barrier q;
    cx q[0], q[1];
    barrier q;
    cx q[1], q[2];

    """
    result = loads(qasm3_string)
    result.unroll()
    assert result.num_qubits == 3
    assert result.num_clbits == 0
    assert result.depth() == 5

    result_copy = result.copy()  # save a copy for in_place=False test

    result.remove_barriers()
    assert result.depth() == 3

    result_copy_2 = result_copy.remove_barriers(in_place=False)
    assert result_copy_2.depth() == 3


def test_qasm3_depth_sparse_operations():
    """Test calculating depth of qasm3 circuit with sparse operations"""
    qasm_string = """
    OPENQASM 3.0;
    gate iswap q0,q1 { s q0; s q1; h q0; cx q0,q1; cx q1,q0; h q1; }
    bit[2] b;
    qubit[2] q;
    s q[0];
    iswap q[0], q[1];
    barrier q;
    z q[1];
    """
    result = loads(qasm_string)
    result.unroll()

    assert result.depth(decompose_native_gates=False) == 8


def test_qasm3_depth_measurement_direct():
    """Test calculating depth of qasm3 circuit with direct measurements"""
    qasm_string = """
OPENQASM 3.0;
gate iswap q0,q1 { s q0; s q1; h q0; cx q0,q1; cx q1,q0; h q1; }
bit[2] b;
qubit[2] q;
s q[0];
iswap q[0], q[1];
z q[1];
b[0] = measure q[0];
b[1] = measure q[1];
    """
    result = loads(qasm_string)
    result.unroll()

    assert result.depth(decompose_native_gates=False) == 8


def test_qasm3_depth_measurement_indirect():
    """Test calculating depth of qasm3 circuit with indirect measurements"""
    qasm_string = """
OPENQASM 3.0;
include "stdgates.inc";
bit[3] c;
qubit[3] q;
cx q[1], q[2];
x q[0];
cx q[1], q[2];
h q[0];
rx(5.917500589065494) q[1];
c[0] = measure q[0];
c[1] = measure q[1];
c[2] = measure q[2];
    """
    result = loads(qasm_string)
    result.unroll()

    assert result.depth() == 4


@pytest.mark.parametrize(
    "program, expected_depth",
    [
        (
            """
OPENQASM 3.0;
include "stdgates.inc";
         
qubit[2] q;
qubit[2] r;
qubit[2] s;
         
h q[0];
h q[1];
h r[0];
""",
            1,
        ),
        (
            """
OPENQASM 3.0;
include "stdgates.inc";

qreg q[2];
creg c[2];

h q[0];
cx q[0], q[1];
h q;

measure q -> c;
     """,
            4,
        ),
        (
            """
OPENQASM 3.0;
include "stdgates.inc";

qreg q[2];

reset q;
reset q[0];
""",
            2,
        ),
        (
            """
OPENQASM 3.0;
include "stdgates.inc";

qreg q[2];

h q[0];
h q[0];
h q[0];
h q[0];

barrier q;

h q[1];
""",
            6,
        ),
        (
            """
OPENQASM 3.0;
include "stdgates.inc";
qubit[3] q;
bit[2] mid;
bit[3] out;
measure q[0] -> mid[0];
measure q[1] -> mid[1]; 
if (mid[0]) {
reset q[0];
reset q[1];
} 
out = measure q;
""",
            3,
        ),
    ],
)
def test_qasm3_depth_no_branching(program, expected_depth):
    """Test calculating depth of qasm3 circuit"""
    result = loads(program)
    result.unroll()
    assert result.depth() == expected_depth


@pytest.mark.parametrize(
    "program, expected_depth",
    [
        (
            """
OPENQASM 3.0;
include "stdgates.inc";

qreg q[2];
creg c[2];

h q[0];
cx q[0], q[1];
measure q[0] -> c[0];
measure q[1] -> c[1];

if (c==1) x q[0];
""",
            4,
        ),
        (
            """
OPENQASM 3.0;
include "stdgates.inc";

qreg q[2];
creg c[2];

h q[0];
cx q[0], q[1];
measure q[0] -> c[0];

if (c==1) measure q[1] -> c[1];
if (c==3) measure q[1] -> c[1];
""",
            5,
        ),
        (
            """
OPENQASM 3.0;
include "stdgates.inc";
qreg q1[3];
qreg q2[3];
creg c1[3];
creg c2[3];

gate big_gate a1, a2, a3, b1, b2, b3
{
    h a1;
}
x q1[0];
barrier q1;
big_gate q1[0],q1[1],q1[2],q2[0],q2[1],q2[2];
x q1[0];
measure q1 -> c1;
if(c1==1) x q2[0];
if(c1==2) x q2[2];
if(c1==3) x q2[1];
measure q2 -> c2;
""",
            8,
        ),
        (
            """
OPENQASM 3.0;
include "stdgates.inc";
gate custom a, b{
    cx a, b;
    h a;
}
qubit[4] q;
bit[4] c;
bit[4] c0;
h q;
measure q -> c0;
if(c0[0]){
    x q[0];
    cx q[0], q[1];
    if (c0[1]){
        cx q[1], q[2];
    }
}
if (c[0]){
    custom q[2], q[3];
}
array[int[32], 8] arr;
arr[0] = 1;
if(arr[0] >= 1){
    h q[0];
    h q[1];
}
""",
            4,
        ),
        (
            """
OPENQASM 3.0;
include "stdgates.inc";
qubit[1] q;
bit[4] c;
if(c == 3){
    h q[0];
}
if(c >= 3){
    h q[0];
} else {
    x q[0];
}
if(c <= 3){
    h q[0];
} else {
    x q[0];
}
if(c[0] < 4){
    h q[0];
} else {
    x q[0];
}
""",
            4,
        ),
        (
            """
OPENQASM 3.0;
include "stdgates.inc";
qubit[2] q;
bit[2] c;
h q[0];
cx q[0], q[1];
c[0] = measure q[0];
c[1] = measure q[1];
if (c[0] == false) {
  if (c[1] == true) {
    x q[0];
  }
  else {
    if (c[1] == false){
      x q[1];
    }
    else {
      z q[0];
    }
  }
}

if (c == 0) {
    x q[0];
}
else {
    y q[1];
}
x q[0];
""",
            6,
        ),
    ],
)
def test_qasm3_depth_branching(program, expected_depth):
    """Test calculating depth of qasm3 circuit with branching conditions"""
    result = loads(program)
    result.unroll()
    result.remove_barriers()
    assert result.depth(decompose_native_gates=False) == expected_depth


def test_qasm3_depth_branching_for_external_gates():
    """Test calculating depth of qasm3 circuit with external gates inside branching conditions"""
    qasm3_string = """
    OPENQASM 3.0;
    include "stdgates.inc";
    bit[2] c;
    gate my_gate q1, q2 {
       h q1;
       cx q1, q2;
       h q2;
    }
    gate my_gate_two q1, q2 {
       cx q1, q2;
    }

    qubit[2] q;
    if (c == 0){
       measure q -> c;
       my_gate q[0], q[1];
    }
    else {
       if (c[0] == false) {
          my_gate q[1], q[0];
       }
       else{
          measure q -> c;
       }
    }
    my_gate_two q[0], q[1];
    """
    result = loads(qasm3_string)
    result._external_gates = ["my_gate", "my_gate_two"]
    assert result.depth() == 2


QASM3_DECOMPOSE_GATE_DEPTH = """
OPENQASM 3.0;
qubit[2] q1;
qreg q[3];
creg c[3];
crx (0.1) q[0], q[2];
rccx q[0], q[1], q1[0];
"""
QASM3_DECOMPOSE_CUSTOM_GATE_DEPTH = """
OPENQASM 3.0;
include "stdgates.inc";
gate custom_crx a, b, {
    crx (0.1) a, b;
}
gate custom_rccx a, b, c{
    rccx a, b, c;
}
qubit[2] q1;
qreg q[3];
custom_crx q[0], q[2];
custom_rccx q[0], q[1], q1[0];
"""


@pytest.mark.parametrize(
    ["input_qasm_str", "before_decompose", "after_decompose"],
    [(QASM3_DECOMPOSE_GATE_DEPTH, 2, 21), (QASM3_DECOMPOSE_CUSTOM_GATE_DEPTH, 2, 21)],
)
def test_gate_depth_decomposable_gates(input_qasm_str, before_decompose, after_decompose):
    result = loads(input_qasm_str)
    assert result.depth(decompose_native_gates=False) == before_decompose
    # by default its true
    assert result.depth() == after_decompose


@pytest.mark.parametrize(
    ["input_qasm_str", "external_gates", "before_decompose", "after_decompose"],
    [
        (QASM3_DECOMPOSE_CUSTOM_GATE_DEPTH, ["custom_crx", "custom_rccx"], 2, 2),
        (QASM3_DECOMPOSE_GATE_DEPTH, ["crx", "rccx"], 2, 2),
    ],
)
def test_gate_depth_decomposable_external_gates(
    input_qasm_str, external_gates, before_decompose, after_decompose
):
    """An external gate skips its decomposition, so it must not count the depth of
    the decomposition it skipped (issue #352)"""
    result = loads(input_qasm_str)
    result._external_gates = external_gates
    assert result.depth(decompose_native_gates=False) == before_decompose
    # by default its true
    assert result.depth() == after_decompose


def test_external_basic_gate_counts_own_depth():
    """One external crz statement is emitted, so it counts as depth 1 (issue #352)"""
    qasm3_string = """
    OPENQASM 3.0;
    include "stdgates.inc";
    qubit[2] q;
    crz(0.5) q[0], q[1];
    """
    result = loads(qasm3_string)
    result.unroll(external_gates=["crz"])
    assert result.depth() == 1


NESTED_EXTERNAL_GATE_DEPTH = """
OPENQASM 3.0;
include "stdgates.inc";
gate inner a, b { crz(0.5) a, b; }
gate outer a, b { inner a, b; h a; }
qubit[2] q;
outer q[0], q[1];
"""


@pytest.mark.parametrize("external_gates", [["outer"], ["inner", "outer"]])
def test_nested_external_custom_gate_counts_own_depth(external_gates):
    """An external custom gate whose body calls another custom gate emits one statement,
    so it counts as depth 1. The two parametrizations failed differently before the fix:
    13 and 2 respectively (issue #367)."""
    result = loads(NESTED_EXTERNAL_GATE_DEPTH)
    result.unroll(external_gates=external_gates)
    assert len(result.unrolled_ast.statements) == 3  # OPENQASM, include, outer
    assert result.depth() == 1


def test_nested_custom_gate_depth_unchanged_without_external_gates():
    """The nested shape still decomposes fully when nothing is external, so the flag
    handling cannot silently suppress ordinary depth counting."""
    result = loads(NESTED_EXTERNAL_GATE_DEPTH)
    result.unroll()
    assert result.depth() == 13


def test_inner_external_gate_records_depth_inside_plain_custom_gate():
    """Only the outermost external gate is skipped, so an inner one still records its own
    depth when the enclosing gate is not external."""
    result = loads(NESTED_EXTERNAL_GATE_DEPTH)
    result.unroll(external_gates=["inner"])
    # inner counts once on q[0], q[1], then `h a` adds one more on q[0]
    assert result.depth() == 2


def test_external_basic_gate_depth_with_neighbours():
    """External gate depth composes with surrounding gates like any single gate"""
    qasm3_string = """
    OPENQASM 3.0;
    include "stdgates.inc";
    qubit[2] q;
    x q[0];
    crz(0.5) q[0], q[1];
    x q[1];
    """
    result = loads(qasm3_string)
    result.unroll(external_gates=["crz"])
    assert result.depth() == 3


@pytest.mark.parametrize("external_gates", [None, ["crz"]])
def test_external_gate_in_conditional_depth(external_gates):
    """A gate inside an if block reports the same depth whether or not it is external:
    the external gate marks the branch qubits itself instead of letting the skipped
    decomposition mark them (issue #352).

    The branch-marking arm is currently also reached by the validation-only call, since
    ``_recording_ext_gate_depth`` guards depth recording but not branch marking. This
    pins the contract so extending that guard cannot regress conditional depth silently.
    """
    qasm3_string = """
    OPENQASM 3.0;
    include "stdgates.inc";
    qubit[3] q;
    bit[1] c;
    c[0] = measure q[0];
    if (c[0] == 1) { crz(0.5) q[1], q[2]; }
    """
    result = loads(qasm3_string)
    result.unroll(external_gates=external_gates)
    assert result.depth() == 2


@pytest.mark.parametrize("external_gates", [None, ["crz"]])
def test_external_gate_in_conditional_on_idle_qubits_depth(external_gates):
    """Same contract when the conditional gate acts on qubits untouched outside the
    branch, so branch marking is the only thing giving them any depth (issue #352)"""
    qasm3_string = """
    OPENQASM 3.0;
    include "stdgates.inc";
    qubit[4] q;
    bit[1] c;
    c[0] = measure q[0];
    if (c[0] == 1) { crz(0.5) q[2], q[3]; }
    """
    result = loads(qasm3_string)
    result.unroll(external_gates=external_gates)
    assert result.depth() == 2


PLAIN_PROGRAM = 'OPENQASM 3.0;\ninclude "stdgates.inc";\nqubit[1] q;\nh q[0];\nx q[0];\n'


class WithoutLastGate(Qasm3Module):
    """Copies all but the last statement. At module level, so that it can be pickled."""

    def __deepcopy__(self, memo):
        other = loads(str(self))
        other._statements.pop()
        return other


class OwnGate(QuantumGate):
    """A gate class of the caller, which deepcopy turns into the gate class pyqasm knows."""

    def __deepcopy__(self, memo):
        gate = QuantumGate.__new__(QuantumGate)
        gate.__dict__ = deepcopy(vars(self), memo)
        return gate


class AtMostThree(list):
    """Statements that deepcopy cuts short, since it fills its copy with append()."""

    def append(self, item):
        if len(self) < 3:
            super().append(item)


def test_depth_works_on_a_copy_made_the_way_the_module_asks_for():
    """It copies with pickle, but not what cannot be pickled or a class with its own copy."""
    module = loads(PLAIN_PROGRAM)
    module.note = lambda: None
    assert module.depth() == 2
    module = loads(PLAIN_PROGRAM)
    module.__class__ = WithoutLastGate
    assert module.depth() == 1


def test_depth_works_on_the_copy_deepcopy_makes_of_the_statements():
    """Test statements that pickle would copy in another way than deepcopy does."""
    program = openqasm3.parse(PLAIN_PROGRAM)
    program.statements[-1].__class__ = OwnGate  # as it is, the visitor refuses this class
    assert loads(program).depth() == 2
    program = openqasm3.parse(PLAIN_PROGRAM)
    program.statements = AtMostThree(program.statements)
    assert loads(program).depth() == 1


class OwnUnroll(Qasm3Module):
    """A caller's module class."""

    def unroll(self, **kwargs):
        """Does nothing."""


class OwnSetting(Enum):
    """A caller's enum with its own way to be pickled, which deepcopy does not use."""

    ON = 1

    def __reduce_ex__(self, protocol):
        return str, ("restored",)


class OwnSettings(dict):
    """A mapping of the caller that takes entries only once its attributes are set."""

    def __init__(self):
        super().__init__()
        self.is_open = True

    def __setitem__(self, key, value):
        if getattr(self, "is_open", False):
            super().__setitem__(key, value)


class CopiedOnce:
    """An object of the caller that refuses its first copy."""

    def __init__(self):
        self.attempts = []

    def __reduce_ex__(self, protocol):
        self.attempts.append(protocol)
        if len(self.attempts) == 1:
            raise RuntimeError("no copy")
        return CopiedOnce, ()


class Proxy:
    """A caller's object that says it is of another class, and remembers being asked."""

    asked = 0

    @property
    def __class__(self):
        Proxy.asked += 1
        return Proxy

    def __deepcopy__(self, memo):
        return self


def test_copy_runs_no_code_of_what_a_caller_attached_before_deepcopy():
    """Test that finding out what an object is does not go through the object itself."""
    module = loads(PLAIN_PROGRAM)
    module.proxy = Proxy()
    Proxy.asked = 0
    module.copy()
    assert Proxy.asked == 0


def test_copy_calls_a_reducer_that_a_caller_registered_once(monkeypatch):
    """Test that an error of a function registered with copyreg reaches the caller."""
    calls = []

    def reduce(gate):
        calls.append(gate)
        raise RuntimeError("no copy")

    monkeypatch.setitem(copyreg.dispatch_table, QuantumGate, reduce)
    with pytest.raises(RuntimeError, match="no copy"):
        loads(PLAIN_PROGRAM).copy()
    assert len(calls) == 1


def test_copy_treats_what_a_caller_attached_as_deepcopy_does():
    """Pickle would bind the method again, fill the mapping first and use the enum's own way."""
    module = loads(PLAIN_PROGRAM)
    own = OwnUnroll(module.name, module.original_program)
    own.unroll = super(OwnUnroll, own).unroll
    assert own.depth() == 2

    events = []
    module.record = events.append
    module.copy().record("seen")
    assert events == ["seen"]

    module = loads(PLAIN_PROGRAM)
    module.setting = OwnSetting.ON
    module.settings = OwnSettings()
    module.settings["format"] = "counts"
    copied = module.copy()
    assert copied.setting is OwnSetting.ON
    assert copied.settings == {"format": "counts"}

    module = loads(PLAIN_PROGRAM)
    module.attached = CopiedOnce()
    with pytest.raises(RuntimeError, match="no copy"):
        module.copy()
    assert len(module.attached.attempts) == 1


@pytest.mark.skipif(
    openqasm3.__version__ not in ("1.0.0", "1.0.1", "1.0.2"),
    reason="pyqasm reads plain lines directly only with these openqasm3 releases",
)
def test_depth_of_plain_gates_needs_no_parser_and_no_deepcopy(monkeypatch):
    """Test that loads() reads plain lines itself and that depth() copies the result with pickle."""
    monkeypatch.setattr(openqasm3, "parse", None)
    monkeypatch.setattr("pyqasm.modules.base.deepcopy", None)
    assert loads(PLAIN_PROGRAM).depth() == 2
