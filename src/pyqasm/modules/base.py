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
Definition of the base Qasm module
"""

from __future__ import annotations

import copyreg
import functools
import io
import pickle
from abc import ABC, abstractmethod
from collections import Counter
from copy import copy, deepcopy
from typing import Any, Callable, Iterator, Optional, Sequence, TypeVar

import openqasm3.ast as qasm3_ast
from openqasm3.ast import BranchingStatement, Program, QuantumGate

from pyqasm.analyzer import Qasm3Analyzer
from pyqasm.decomposer import Decomposer
from pyqasm.elements import BasisSet, ClbitDepthNode, QubitDepthNode
from pyqasm.exceptions import UnrollError, ValidationError
from pyqasm.maps import QUANTUM_STATEMENTS
from pyqasm.maps.decomposition_rules import DECOMPOSITION_RULES
from pyqasm.visitor import QasmVisitor, ScopeManager

StatementT = TypeVar("StatementT", bound=qasm3_ast.QASMNode)


def iter_quantum_statements(
    statements: Sequence[qasm3_ast.QASMNode],
) -> Iterator[qasm3_ast.Statement]:
    """Yield the quantum statements in a statement list, nested ones included.

    ``box`` and ``if`` blocks survive unrolling with their bodies intact, so a pass that
    rewrites qubit operands has to reach the statements inside them too. Loop and switch
    bodies only exist before unrolling, but walking them lets the same pass work on a
    module that has not been unrolled (issue #354).

    Walking a body that may never execute makes the pre-unroll answer an
    over-approximation: a statement in a zero-iteration loop, an unmatched switch case or
    an ``if (false)`` block is reported even though the unrolled program never runs it.
    That is the safe direction for the callers here -- a false positive beats missing a
    measurement -- but a caller branching on the result should unroll first if it needs
    an exact answer.

    Operand-rewriting callers rely on ``unroll()`` having run first, which expands loops
    and switches away. Reading ``_unrolled_ast`` without unrolling can reach a ``q[i]``
    inside a loop body, whose index is an ``Identifier`` rather than a literal.

    Args:
        statements (Sequence[qasm3_ast.QASMNode]): The statements to walk.

    Yields:
        qasm3_ast.Statement: Each quantum statement, in program order.
    """
    for stmt in statements:
        if isinstance(stmt, qasm3_ast.Box):
            yield from iter_quantum_statements(stmt.body)
        elif isinstance(stmt, BranchingStatement):
            yield from iter_quantum_statements(stmt.if_block)
            yield from iter_quantum_statements(stmt.else_block)
        elif isinstance(stmt, (qasm3_ast.ForInLoop, qasm3_ast.WhileLoop)):
            yield from iter_quantum_statements(stmt.block)
        elif isinstance(stmt, qasm3_ast.SwitchStatement):
            for _, case_block in stmt.cases:
                yield from iter_quantum_statements(case_block.statements)
            if stmt.default is not None:
                yield from iter_quantum_statements(stmt.default.statements)
        elif isinstance(stmt, QUANTUM_STATEMENTS):
            yield stmt


def drop_statements(statements: list[StatementT], unwanted: type) -> list[StatementT]:
    """Return the statements without those of the unwanted type, nested ones included.

    A container whose body is filtered is shallow-copied first, so the caller's nodes are
    left untouched. Without that, an in-place removal would reach through the shared AST
    and strip nested statements out of the module's own ``original_program``, which stays
    exposed as a public property -- leaving it neither the original nor the filtered
    result. Statements that are kept unchanged are shared, not copied.

    A box left with an empty body is dropped, since pyqasm rejects a box that holds no
    statement. An emptied loop or switch case is kept: both re-serialize, re-parse and
    unroll cleanly, and dropping an emptied ``while`` would turn a non-terminating loop
    into a no-op rather than preserving what the program said.

    Args:
        statements (list[StatementT]): The statements to filter.
        unwanted (type): The statement type to remove.

    Returns:
        list[StatementT]: The remaining statements.
    """
    kept: list[StatementT] = []
    for stmt in statements:
        if isinstance(stmt, qasm3_ast.Box):
            stmt = copy(stmt)
            stmt.body = drop_statements(stmt.body, unwanted)
            if not stmt.body:
                continue
        elif isinstance(stmt, BranchingStatement):
            stmt = copy(stmt)
            stmt.if_block = drop_statements(stmt.if_block, unwanted)
            stmt.else_block = drop_statements(stmt.else_block, unwanted)
        elif isinstance(stmt, (qasm3_ast.ForInLoop, qasm3_ast.WhileLoop)):
            stmt = copy(stmt)
            stmt.block = drop_statements(stmt.block, unwanted)
        elif isinstance(stmt, qasm3_ast.SwitchStatement):
            stmt = copy(stmt)
            stmt.cases = [
                (labels, copy_block(case_block, drop_statements(case_block.statements, unwanted)))
                for labels, case_block in stmt.cases
            ]
            if stmt.default is not None:
                stmt.default = copy_block(
                    stmt.default, drop_statements(stmt.default.statements, unwanted)
                )
        elif isinstance(stmt, unwanted):
            continue
        kept.append(stmt)
    return kept


def copy_block(block: qasm3_ast.CompoundStatement, statements: list) -> qasm3_ast.CompoundStatement:
    """Return a shallow copy of a switch case/default block carrying new statements.

    Args:
        block (qasm3_ast.CompoundStatement): The block to copy.
        statements (list): The statements the copy should hold.

    Returns:
        qasm3_ast.CompoundStatement: The copied block.
    """
    new_block = copy(block)
    new_block.statements = statements
    return new_block


class _KnownTypesPickler(pickle.Pickler):
    """Refuses every object that is not of a type pyqasm knows, before it runs any code of it.

    pickle and deepcopy treat plain Python values and the classes of these packages alike. They
    can differ for anything else that a caller attached, such as a bound method or an object
    with its own way to be copied.
    """

    _PACKAGES = ("pyqasm", "openqasm3", "openpulse")

    def reducer_override(self, obj: Any) -> Any:
        """Called for each object but plain numbers, strings, lists, tuples, sets and dicts."""
        # not isinstance(), which can ask the object for its class
        cls = obj if issubclass(type(obj), type) else type(obj)
        if (
            cls.__module__.partition(".")[0] not in self._PACKAGES
            or cls in copyreg.dispatch_table  # a caller registered a function for it
        ):
            raise pickle.PicklingError("deepcopy may copy this object differently")
        return NotImplemented


F = TypeVar("F", bound=Callable[..., Any])


def track_user_operation(func: F) -> F:
    """Decorator to track user operations on a QasmModule."""

    @functools.wraps(func)
    def wrapper(self, *args, **kwargs):
        """Wrapper that logs the operation and its arguments."""
        func_name = func.__name__
        log_message = func_name

        if func_name == "depth":
            decompose_native_gates = kwargs.get("decompose_native_gates", True)
            if args:
                decompose_native_gates = args[0]
            log_message = f"depth(decompose_native_gates={decompose_native_gates})"
        elif func_name == "unroll":
            log_message = f"unroll({kwargs or {}})"
        elif func_name == "rebase":
            target_basis_set = args[0]
            log_message = f"rebase({target_basis_set})"

        self._user_operations.append(log_message)
        return func(self, *args, **kwargs)

    return wrapper  # type: ignore


class QasmModule(ABC):  # pylint: disable=too-many-instance-attributes, too-many-public-methods
    """Abstract class for a Qasm module.

    Args:
        name (str): Name of the module.
        program (Program): The original openqasm3 program.
    """

    def __init__(self, name: str, program: Program):
        self._name = name
        self._original_program = program
        self._statements = program.statements
        self._num_qubits = -1
        self._num_clbits = -1
        self._qubit_depths: dict[tuple[str, int], QubitDepthNode] = {}
        self._clbit_depths: dict[tuple[str, int], ClbitDepthNode] = {}
        self._qubit_registers: dict[str, int] = {}
        self._classical_registers: dict[str, int] = {}
        self._has_measurements: Optional[bool] = None
        self._has_barriers: Optional[bool] = None
        self._validated_program = False
        self._unrolled_ast = Program(statements=[])
        self._external_gates: list[str] = []
        # declared `opaque` in the source, so unroll() never flushes these
        self._opaque_gates: set[str] = set()
        self._decompose_native_gates: Optional[bool] = None
        self._device_qubits: Optional[int] = None
        self._consolidate_qubits: Optional[bool] = False
        self._user_operations: list[str] = ["load"]
        self._device_cycle_time: Optional[int] = None
        self._compiler_angle_type_size: Optional[int] = None
        self._extern_functions: dict[str, tuple[list[str], str]] = {}
        self._frame_in_def_cal: Optional[bool] = True
        self._frame_limit_per_port: Optional[int] = None
        self._play_in_cal: Optional[bool] = True
        self._compact_gate_arguments: bool = False

    @property
    def name(self) -> str:
        """Returns the name of the module."""
        return self._name

    @property
    def history(self) -> list[str]:
        """Returns the user operations performed on the module."""
        return self._user_operations

    @property
    def num_qubits(self) -> int:
        """Returns the number of qubits in the circuit."""
        if self._num_qubits == -1:
            self._num_qubits = 0
            self.validate()
        return self._num_qubits

    @num_qubits.setter
    def num_qubits(self, value: int) -> None:
        """Setter for the number of qubits."""
        self._num_qubits = value

    def _add_qubit_register(self, reg_name: str, num_qubits: int) -> None:
        """Add qubits to the module.

        Args:
            num_qubits (int): The number of qubits to add to the module.
        """
        self._qubit_registers[reg_name] = num_qubits
        self._num_qubits += num_qubits

    @property
    def num_clbits(self) -> int:
        """Returns the number of classical bits in the circuit."""
        if self._num_clbits == -1:
            self._num_clbits = 0
            self.validate()
        return self._num_clbits

    @num_clbits.setter
    def num_clbits(self, value: int) -> None:
        """Setter for the number of classical bits."""
        self._num_clbits = value

    def _add_classical_register(self, reg_name: str, num_clbits: int) -> None:
        """Add classical bits to the module.

        Args:
            num_clbits (int): The number of classical bits to add to the module.
        """
        self._classical_registers[reg_name] = num_clbits
        self._num_clbits += num_clbits

    @property
    def compact_gate_arguments(self) -> bool:
        """Whether printing drops the spaces around '*', '/' and '**' in gate arguments.

        When true, the module prints ``rx(pi/2)`` instead of ``rx(pi / 2)``. Some vendors
        (e.g. Diraq) match rotation angles textually and only accept the compact spelling.
        """
        return self._compact_gate_arguments

    @compact_gate_arguments.setter
    def compact_gate_arguments(self, value: bool) -> None:
        """Set whether printing drops the spaces around '*', '/' and '**' in gate arguments."""
        self._compact_gate_arguments = value

    @property
    def original_program(self) -> Program:
        """Returns the program AST for the original qasm supplied by the user."""
        return self._original_program

    @property
    def unrolled_ast(self) -> Program:
        """Returns the unrolled AST for the module."""
        return self._unrolled_ast

    @unrolled_ast.setter
    def unrolled_ast(self, value: Program) -> None:
        """Setter for the unrolled AST."""
        self._unrolled_ast = value

    def has_measurements(self) -> bool:
        """Check if the module has any measurement operations.

        On a module that has not been unrolled this is an over-approximation: a
        measurement inside a zero-iteration loop, an unmatched switch case or an
        ``if (false)`` block counts, even though the unrolled program never runs it.
        Unroll first if an exact answer is needed.

        Returns:
            bool: True if the module has measurement operations, False otherwise.
        """
        if self._has_measurements is None:
            self._has_measurements = False
            # try to check in the unrolled version as that will a better indicator of
            # the presence of measurements
            stmts_to_check = (
                self._unrolled_ast.statements
                if len(self._unrolled_ast.statements) > 0
                else self._statements
            )
            for stmt in iter_quantum_statements(stmts_to_check):
                if isinstance(stmt, qasm3_ast.QuantumMeasurementStatement):
                    self._has_measurements = True
                    break
        return self._has_measurements

    @track_user_operation
    def remove_measurements(self, in_place: bool = True) -> Optional["QasmModule"]:
        """Remove the measurement operations.

        Args:
            in_place (bool): Flag to indicate if the removal should be done in place.

        Returns:
            QasmModule: The module with the measurements removed if in_place is False.
        """
        # copy first: the filtering rewrites nested box and if bodies in place, so it
        # has to run on the module that is being returned
        curr_module = self if in_place else self.copy()
        stmt_list = (
            curr_module._statements
            if len(curr_module._unrolled_ast.statements) == 0
            else curr_module._unrolled_ast.statements
        )
        stmts_without_meas = drop_statements(stmt_list, qasm3_ast.QuantumMeasurementStatement)

        for qubit in curr_module._qubit_depths.values():
            qubit.num_measurements = 0
        for clbit in curr_module._clbit_depths.values():
            clbit.num_measurements = 0

        curr_module._has_measurements = False
        curr_module._statements = stmts_without_meas
        curr_module._unrolled_ast.statements = stmts_without_meas

        return curr_module

    def has_barriers(self) -> bool:
        """Check if the module has any barrier operations.

        On a module that has not been unrolled this is an over-approximation: a barrier
        inside a zero-iteration loop, an unmatched switch case or an ``if (false)`` block
        counts, even though the unrolled program never runs it. Unroll first if an exact
        answer is needed.

        Returns:
            bool: True if the module has barrier operations, False otherwise.
        """
        if self._has_barriers is None:
            self._has_barriers = False
            # try to check in the unrolled version as that will a better indicator of
            # the presence of barriers
            stmts_to_check = (
                self._unrolled_ast.statements
                if len(self._unrolled_ast.statements) > 0
                else self._statements
            )
            for stmt in iter_quantum_statements(stmts_to_check):
                if isinstance(stmt, qasm3_ast.QuantumBarrier):
                    self._has_barriers = True
                    break
        return self._has_barriers

    @track_user_operation
    def remove_barriers(self, in_place: bool = True) -> Optional["QasmModule"]:
        """Remove the barrier operations.

        Args:
            in_place (bool): Flag to indicate if the removal should be done in place.

        Returns:
            QasmModule: The module with the barriers removed if in_place is False
        """
        # copy first, as in remove_measurements: nested bodies are filtered in place
        curr_module = self if in_place else self.copy()
        stmt_list = (
            curr_module._statements
            if len(curr_module._unrolled_ast.statements) == 0
            else curr_module._unrolled_ast.statements
        )
        stmts_without_barriers = drop_statements(stmt_list, qasm3_ast.QuantumBarrier)

        for qubit in curr_module._qubit_depths.values():
            qubit.num_barriers = 0

        curr_module._has_barriers = False
        curr_module._statements = stmts_without_barriers
        curr_module._unrolled_ast.statements = stmts_without_barriers

        return curr_module

    @track_user_operation
    def remove_includes(self, in_place: bool = True) -> Optional["QasmModule"]:
        """Remove the include statements from the module.

        Args:
            in_place (bool): Flag to indicate if the removal should be done in place.

        Returns:
            QasmModule: The module with the includes removed if in_place is False, None otherwise.
        """
        stmt_list = (
            self._statements
            if len(self._unrolled_ast.statements) == 0
            else self._unrolled_ast.statements
        )
        stmts_without_includes = [
            stmt for stmt in stmt_list if not isinstance(stmt, qasm3_ast.Include)
        ]
        curr_module = self
        if not in_place:
            curr_module = self.copy()

        curr_module._statements = stmts_without_includes
        curr_module._unrolled_ast.statements = stmts_without_includes

        return curr_module

    @track_user_operation
    def depth(self, decompose_native_gates: bool = True) -> int:
        """Calculate the depth of the unrolled openqasm program.

        Args:
            decompose_native_gates (bool): If True, calculate depth after decomposing gates.
                If False, treat all decomposable gates as a single gate operation.
                Defaults to True.

        Returns:
            int: The depth of the current "unrolled" openqasm program.
        """
        # 1. Since the program will be unrolled before its execution on a QC, it makes sense to
        # calculate the depth of the unrolled program.

        # We are performing operations in place, thus we need to calculate depth
        # at "each instance of the function call".
        # TODO: optimize by tracking whether the program changed since we
        # last calculated the depth

        qasm_module = self.copy()
        qasm_module._qubit_depths = {}
        qasm_module._clbit_depths = {}
        qasm_module._decompose_native_gates = decompose_native_gates
        # Unroll using any external gates that have been recorded for this
        # module
        qasm_module.unroll(external_gates=self._external_gates)

        max_depth = 0
        max_qubit_depth, max_clbit_depth = 0, 0

        # calculate the depth using the qubit and clbit depths
        if len(qasm_module._qubit_depths) != 0:
            max_qubit_depth = max(qubit.depth for qubit in qasm_module._qubit_depths.values())
        if len(qasm_module._clbit_depths) != 0:
            max_clbit_depth = max(clbit.depth for clbit in qasm_module._clbit_depths.values())
        max_depth = max(max_qubit_depth, max_clbit_depth)
        return max_depth

    def _remap_qubits(self, reg_name: str, size: int, idle_indices: list[int]) -> None:
        """Remap the qubits in a register after removing idle qubits and update the operations
        using this register accordingly.

        Args:
            reg_name (str): The name of the register to be remapped.
            size (int): The size of the register.
            idle_indices (list[int]): Indices of idle qubits to be remapped away.
        """

        used_indices = [idx for idx in range(size) if idx not in idle_indices]
        new_size = size - len(idle_indices)
        idx_map = {used_indices[i]: i for i in range(new_size)}  # old_idx : new_idx

        # Example -
        # reg_name = "q", size = 5, idle_indices = [1, 3]
        # used_indices = [0, 2, 4], new_size = 3
        # idx_map = {0: 0, 2: 1, 4: 2}

        # update the qubit register size
        self._qubit_registers[reg_name] = new_size

        # update the qubit declaration in the unrolled ast
        for stmt in self._unrolled_ast.statements:
            if isinstance(stmt, qasm3_ast.QubitDeclaration):
                if stmt.qubit.name == reg_name:
                    stmt.size.value = new_size  # type: ignore[union-attr]
                    break

        # update the qubit depths
        for idx in used_indices:
            qubit = self._qubit_depths[(reg_name, idx)]
            qubit.reg_index = idx_map[idx]
            self._qubit_depths[(reg_name, idx_map[idx])] = deepcopy(qubit)
            del self._qubit_depths[(reg_name, idx)]

        # update the operations that use the qubits
        # the negctrl expansion in the visitor re-inserts the same QuantumGate object before
        # and after the controlled gate, so a single index node can be reached more than once;
        # track visited nodes so it is remapped exactly once
        visited_node_ids = set()
        for operation in iter_quantum_statements(self._unrolled_ast.statements):
            bit_list = Qasm3Analyzer.get_op_bit_list(operation)
            for bit in bit_list:
                if not isinstance(bit, qasm3_ast.IndexedIdentifier):
                    continue  # physical qubit ("$n"): not part of any register
                if bit.name.name == reg_name:
                    index_node = bit.indices[0][0]  # type: ignore[index]
                    if id(index_node) in visited_node_ids:
                        continue
                    visited_node_ids.add(id(index_node))
                    index_node.value = idx_map[index_node.value]  # type: ignore[union-attr]

    def _get_idle_qubit_indices(self) -> dict[str, list[int]]:
        """Get the indices of the idle qubits in the module.

        Returns:
            dict[str, list[int]]: A dictionary mapping the register name
                to the list of idle qubit indices in that register.
        """
        idle_qubits = [qubit for qubit in self._qubit_depths.values() if qubit.is_idle()]

        # re-map the idle qubits as {reg_name: [indices]}
        qubit_indices: dict[str, list[int]] = {}
        for qubit in idle_qubits:
            if qubit.reg_name not in qubit_indices:
                qubit_indices[qubit.reg_name] = []
            qubit_indices[qubit.reg_name].append(qubit.reg_index)

        return qubit_indices

    def populate_idle_qubits(self, in_place: bool = True) -> QasmModule:
        """Populate the idle qubits in the module with identity gates.

        Note: unrolling is not performed while calling this function.

        Args:
            in_place (bool): Flag to indicate if the population should be done in place.

        Returns:
            QasmModule: The module with the idle qubits populated. If in_place is False, a new
                        module with the populated idle qubits is returned.

        """
        qasm_module = self if in_place else self.copy()
        qasm_module.validate()

        idle_qubit_indices = qasm_module._get_idle_qubit_indices()

        id_gate_list = []
        for reg_name, idle_indices in idle_qubit_indices.items():
            for idx in idle_indices:
                # increment the depth of the idle qubits by 1
                qasm_module._qubit_depths[(reg_name, idx)].depth += 1

                # add an identity gate to the qubits that are idle
                id_gate = qasm3_ast.QuantumGate(
                    modifiers=[],
                    name=qasm3_ast.Identifier(name="id"),
                    arguments=[],
                    qubits=[
                        qasm3_ast.IndexedIdentifier(
                            name=qasm3_ast.Identifier(name=reg_name),
                            indices=[[qasm3_ast.IntegerLiteral(value=idx)]],
                        )
                    ],
                )
                id_gate_list.append(id_gate)

        qasm_module.original_program.statements.extend(id_gate_list)
        qasm_module._statements = qasm_module.original_program.statements

        return qasm_module

    def remove_idle_qubits(self, in_place: bool = True) -> QasmModule:
        """Remove idle qubits from the module. Either collapse the size of a partially used
        quantum register OR remove the unused quantum register entirely.

        Will unroll the module if not already done.

        Args:
            in_place (bool): Flag to indicate if the removal should be done in place.

        Returns:
            QasmModule: The module the idle qubits removed. If in_place is False, a new module
                        with the reversed qubit order is returned.
        """

        qasm_module = self if in_place else self.copy()
        qasm_module.unroll()

        idle_qubit_indices = qasm_module._get_idle_qubit_indices()

        for reg_name, idle_indices in idle_qubit_indices.items():
            # we have removed the idle qubits, so we can remove them from depth map
            for idle_idx in idle_indices:
                del qasm_module._qubit_depths[(reg_name, idle_idx)]

            size = qasm_module._qubit_registers[reg_name]

            if len(idle_indices) == size:  # all qubits are idle

                # remove the declaration from the unrolled ast
                for stmt in qasm_module._unrolled_ast.statements:
                    if isinstance(stmt, qasm3_ast.QubitDeclaration):
                        if stmt.qubit.name == reg_name:
                            qasm_module._unrolled_ast.statements.remove(stmt)
                            qasm_module._statements.remove(stmt)
                            break

                del qasm_module._qubit_registers[reg_name]
                # we do not need to change any other operation as there will be no qubit usage
                # if the complete register was unused

            elif len(idle_indices) != 0:  # partially used register
                qasm_module._remap_qubits(reg_name, size, idle_indices)

            # update the number of qubits
            qasm_module._num_qubits -= len(idle_indices)

        # the original ast will need to be updated to the unrolled ast as if we call the
        # unroll operation again, it will incorrectly choose the original ast WITH THE IDLE QUBITS
        qasm_module._statements = qasm_module._unrolled_ast.statements

        return qasm_module

    @track_user_operation
    def reverse_qubit_order(self, in_place: bool = True) -> QasmModule:
        """Reverse the order of qubits in the module.

        Will unroll the module if not already done.

        Args:
            in_place (bool): Flag to indicate if the reversal should be done in place.

        Returns:
            QasmModule: The module the qubit order reversed. If in_place is False, a new module
                        with the reversed qubit order is returned.
        """

        qasm_module = self if in_place else self.copy()
        qasm_module.unroll()

        new_qubit_mappings = {}
        for register, size in self._qubit_registers.items():
            new_qubit_mappings[register] = {0: 0}
            if size > 1:
                new_qubit_mappings[register] = {old_id: size - old_id - 1 for old_id in range(size)}

        # Example -
        # q[0], q[1], q[2], q[3] -> q[3], q[2], q[1], q[0]
        # new_qubit_mappings = {"q": {0: 3, 1: 2, 2: 1, 3: 0}}

        # 1. Qubit depths will be recalculated whenever we calculate the depth so we do not update
        #    the depth maps here

        # 2. replace each qubit index in the Quantum Operations with the new index
        for operation in iter_quantum_statements(qasm_module._unrolled_ast.statements):
            bit_list = Qasm3Analyzer.get_op_bit_list(operation)
            for bit in bit_list:
                if not isinstance(bit, qasm3_ast.IndexedIdentifier):
                    continue  # physical qubit ("$n"): not part of any register
                curr_reg_name = bit.name.name
                index_node = bit.indices[0][0]  # type: ignore[index]
                curr_reg_idx = index_node.value  # type: ignore[union-attr]
                new_reg_idx = new_qubit_mappings[curr_reg_name][curr_reg_idx]

                # make the idx -ve so that this is not touched
                # while updating the same index later

                # idx -> -1 * idx - 1 as we also have to look at index 0
                # which will remain 0 if we just multiply by -1
                index_node.value = -1 * new_reg_idx - 1  # type: ignore[union-attr]

        # remove the -ve marker
        for operation in iter_quantum_statements(qasm_module._unrolled_ast.statements):
            bit_list = Qasm3Analyzer.get_op_bit_list(operation)
            for bit in bit_list:
                if not isinstance(bit, qasm3_ast.IndexedIdentifier):
                    continue
                index_node = bit.indices[0][0]  # type: ignore[index]
                if index_node.value < 0:  # type: ignore[union-attr]
                    index_node.value += 1  # type: ignore[union-attr]
                    index_node.value *= -1  # type: ignore[union-attr]

        # 3. update the original AST with the unrolled AST
        qasm_module._statements = qasm_module._unrolled_ast.statements

        # 4. return the module
        return qasm_module

    @track_user_operation
    def validate(self) -> None:
        """Validate the module."""
        if self._validated_program is True:
            return
        try:
            self.num_qubits, self.num_clbits = 0, 0
            visitor = QasmVisitor(self, ScopeManager(), check_only=True)
            self.accept(visitor)
            # Implicit validation: check total qubits if device_qubits is set and not consolidating
            if self._device_qubits:
                if self.num_qubits > self._device_qubits:
                    raise ValidationError(
                        # pylint: disable-next=line-too-long
                        f"Total qubits '{self.num_qubits}' exceed device qubits '{self._device_qubits}'."
                    )
        except (ValidationError, NotImplementedError) as err:
            self.num_qubits, self.num_clbits = -1, -1
            raise err
        self._validated_program = True

    @track_user_operation
    def unroll(self, **kwargs: Any) -> None:
        """Unroll the module into basic qasm operations.

        Args:
            **kwargs: Additional arguments to pass to the QasmVisitor.
                external_gates (list[str]): List of gates that should not be unrolled.
                unroll_barriers (bool): If True, barriers will be unrolled. Defaults to True.
                max_loop_iters (int): Max number of iterations for unrolling loops. Defaults to 1e9.
                check_only (bool): If True, only check the program without executing it.
                    Defaults to False.
                consolidate_qubits (bool): If True, consolidate all quantum registers into
                    single register.

        Raises:
            ValidationError: If the module fails validation during unrolling.
            UnrollError: If an error occurs during the unrolling process.

        Notes:
            This method resets the module's qubit and classical bit counts before unrolling,
            and sets them to -1 if an error occurs during unrolling. ``device_qubits`` is set
            on the module at load time -- ``loads(program, device_qubits=N)`` -- not through
            ``unroll()``. When unset and ``consolidate_qubits=True``, it defaults to the
            program's total qubit count.
        """
        if not kwargs:
            kwargs = {}

        try:
            self.num_qubits, self.num_clbits = 0, 0
            if ext_gates := kwargs.get("external_gates"):
                self._external_gates = ext_gates
            else:
                self._external_gates = []
            if consolidate_qbts := kwargs.get("consolidate_qubits"):
                self._consolidate_qubits = consolidate_qbts
            visitor = QasmVisitor(module=self, scope_manager=ScopeManager(), **kwargs)
            self.accept(visitor)
        except (ValidationError, UnrollError) as err:
            # reset the unrolled ast and qasm
            self.num_qubits, self.num_clbits = -1, -1
            self._unrolled_ast = Program(statements=[], version=self.original_program.version)
            raise err

    @track_user_operation
    def rebase(self, target_basis_set: BasisSet, in_place: bool = True) -> QasmModule:
        """Rebase the AST to use a specified target basis set.

        Note: Will unroll the module if not already done.

        Args:
            target_basis_set (BasisSet): The target basis set to rebase the module to.
            in_place (bool): Flag to indicate if the rebase operation should be done in place.

        Returns:
            QasmModule: The module with the gates rebased to the target basis set.
        """
        if target_basis_set not in DECOMPOSITION_RULES:
            raise ValueError(f"Target basis set '{target_basis_set}' is not defined.")

        qasm_module = self if in_place else self.copy()

        if len(qasm_module._unrolled_ast.statements) == 0:
            qasm_module.unroll()

        rebased_statements = []

        for statement in qasm_module._unrolled_ast.statements:
            if isinstance(statement, QuantumGate):
                gate_name = statement.name.name

                # Decompose the gate
                processed_gates_list = Decomposer.process_gate_statement(
                    gate_name, statement, target_basis_set
                )
                for processed_gate in processed_gates_list:
                    rebased_statements.append(processed_gate)

            elif isinstance(statement, BranchingStatement):
                # Recursively process the if_block and else_block

                rebased_statements.append(
                    Decomposer.process_branching_statement(statement, target_basis_set)
                )

            else:
                # Non-gate statements are directly appended
                rebased_statements.append(statement)

        # Replace the unrolled AST with the rebased one
        qasm_module._unrolled_ast.statements = rebased_statements

        return qasm_module

    def _get_gate_counts(self) -> dict[str, int]:
        """Return a dictionary of gate counts in the unrolled program.

        Returns:
            dict[str, int]: A dictionary of gate counts.
        """
        if not self._unrolled_ast.statements:
            self.unroll()

        gate_nodes = [
            s for s in self._unrolled_ast.statements if isinstance(s, qasm3_ast.QuantumGate)
        ]
        return dict(Counter(gate.name.name for gate in gate_nodes))

    def compare(self, other_module: QasmModule) -> None:
        """Compare two QasmModule objects across multiple attributes.

        Args:
            other_module (QasmModule): The module to compare with.
        """
        try:  # pylint: disable-next=import-outside-toplevel
            from tabulate import tabulate
        except ImportError as exc:
            raise ImportError("tabulate is required for the compare method. ") from exc

        if not isinstance(other_module, QasmModule):
            raise TypeError(f"Expected QasmModule instance, got {type(other_module).__name__}")

        self_counts = self._get_gate_counts()
        other_counts = other_module._get_gate_counts()
        all_gates = sorted(list(set(self_counts) | set(other_counts)))

        # Format lists into multi-line strings for better readability
        self_history_str = "\n".join(map(str, self.history))
        other_history_str = "\n".join(map(str, other_module.history))
        self_ext_gates_str = "\n".join(self._external_gates)
        other_ext_gates_str = "\n".join(other_module._external_gates)

        table_data: list[list[Any]] = [
            ["Qubits", self.num_qubits, other_module.num_qubits],
            ["Classical Bits", self.num_clbits, other_module.num_clbits],
            ["Measurements", self.has_measurements(), other_module.has_measurements()],
            ["Barriers", self.has_barriers(), other_module.has_barriers()],
            ["Depth", self.depth(), other_module.depth()],
            ["External Gates", self_ext_gates_str, other_ext_gates_str],
            ["History", self_history_str, other_history_str],
            ["-" * 15, "-" * 15, "-" * 15],  # Separator
            ["Gate Counts", "Self", "Other"],
            ["-" * 15, "-" * 15, "-" * 15],  # Separator
        ]

        for gate in all_gates:
            table_data.append([gate, self_counts.get(gate, 0), other_counts.get(gate, 0)])

        print(
            tabulate(
                table_data,
                headers=["Attribute", "Self", "Other"],
                tablefmt="grid",
            )
        )

    def __str__(self) -> str:
        """Return the string representation of the QASM program.

        Returns:
            str: The string representation of the module.
        """

        if len(self._unrolled_ast.statements) > 1:
            return self._qasm_ast_to_str(self.unrolled_ast)
        return self._qasm_ast_to_str(self.original_program)

    def copy(self) -> QasmModule:
        """Return a deep copy of the module.

        ``pickle`` makes it, which is faster than ``copy.deepcopy``, if the module holds only
        plain Python values and objects of pyqasm and its parser. Otherwise ``deepcopy`` does.
        ``pickle`` can make new number objects. That shows only for NaN, which compares unequal
        even to itself: a syntax tree that holds one can compare unequal to its copy.
        """
        try:
            buffer = io.BytesIO()
            # protocol 4 is the one deepcopy asks an object for
            _KnownTypesPickler(buffer, 4).dump(self)
            return pickle.loads(buffer.getvalue())
        except Exception:  # pylint: disable=broad-exception-caught
            # nothing of the caller's has run yet, so deepcopy raises any error of its own
            return deepcopy(self)

    def finalize(self, statements: list[qasm3_ast.Statement]) -> list[qasm3_ast.Statement]:
        """Apply dialect-specific transformations to the finalized statement list.

        Runs after the visitor has unrolled and finalized the program, on the
        statements about to become the unrolled AST. The base implementation
        returns them unchanged; a subclass overrides this when its dialect
        cannot express something the unroller emits.

        Args:
            statements (list[Statement]): The finalized statements.

        Returns:
            list[Statement]: The statements to store as the unrolled AST.
        """
        return statements

    @abstractmethod
    def _qasm_ast_to_str(self, qasm_ast: Program) -> str:
        """Convert the qasm AST to a string."""

    @abstractmethod
    def accept(self, visitor: QasmVisitor) -> None:
        """Accept a visitor for the module.

        Args:
            visitor (QasmVisitor): The visitor to accept.
        """
