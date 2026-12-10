"""Pure-Python + PyTorch CPU ONNX runner for CleanupTaggerV3.1 on Windows and Linux.

Loads ``cleanup_tagger_v3.int8.onnx`` with zero external protobuf/onnxruntime
dependencies, folds ``DynamicQuantizeLinear -> MatMulInteger -> Cast -> Mul``
weight-only INT8 projections to FP32 ``MatMul`` (matching Hex's
``onnx/model.rs`` so GeGLU outlier channels are never crushed by per-tensor
activation quantization), and executes the pruned graph on PyTorch CPU.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import struct

import numpy as np
import torch

HEAD_OUTPUTS = (
    "action_logits",
    "left_punct_proj",
    "right_punct_proj",
    "case_logits",
    "span_logits",
)
HEAD_WIDTHS = (15, 64, 64, 4, 11)

# ONNX TensorProto.DataType -> (numpy dtype, torch dtype)
_ONNX_DTYPES: dict[int, tuple[np.dtype, torch.dtype]] = {
    1: (np.dtype("<f4"), torch.float32),   # FLOAT
    2: (np.dtype("u1"), torch.uint8),      # UINT8
    3: (np.dtype("i1"), torch.int8),       # INT8
    4: (np.dtype("<u2"), torch.int32),     # UINT16 (rare)
    5: (np.dtype("<i2"), torch.int16),     # INT16
    6: (np.dtype("<i4"), torch.int32),     # INT32
    7: (np.dtype("<i8"), torch.int64),     # INT64
    9: (np.dtype("?"), torch.bool),        # BOOL
    10: (np.dtype("<f2"), torch.float16),  # FLOAT16
    11: (np.dtype("<f8"), torch.float64),  # DOUBLE
}


# --- Minimal Protobuf Wire Decoder for ONNX ModelProto / GraphProto ---

def _read_varint(buf: memoryview, pos: int) -> tuple[int, int]:
    shift = 0
    val = 0
    while True:
        b = buf[pos]
        pos += 1
        val |= (b & 0x7F) << shift
        if not (b & 0x80):
            return val, pos
        shift += 7


def _to_signed_i64(u: int) -> int:
    return u - (1 << 64) if u >= (1 << 63) else u


def _iter_fields(buf: memoryview):
    pos = 0
    end = len(buf)
    while pos < end:
        tag, pos = _read_varint(buf, pos)
        field = tag >> 3
        wt = tag & 7
        if wt == 0:
            v, pos = _read_varint(buf, pos)
            yield field, wt, v
        elif wt == 1:
            yield field, wt, buf[pos:pos + 8]
            pos += 8
        elif wt == 2:
            ln, pos = _read_varint(buf, pos)
            yield field, wt, buf[pos:pos + ln]
            pos += ln
        elif wt == 5:
            yield field, wt, buf[pos:pos + 4]
            pos += 4
        else:
            raise ValueError(f"Unsupported protobuf wire type {wt}")


def _decode_packed_varints(buf: memoryview) -> list[int]:
    out: list[int] = []
    pos = 0
    end = len(buf)
    while pos < end:
        v, pos = _read_varint(buf, pos)
        out.append(_to_signed_i64(v))
    return out


def _parse_tensor_proto(buf: memoryview) -> tuple[str, np.ndarray]:
    dims: list[int] = []
    dtype_id = 0
    name = ""
    raw_data: bytes | None = None
    float_data: list[float] = []
    int32_data: list[int] = []
    int64_data: list[int] = []
    double_data: list[float] = []

    for field, wt, val in _iter_fields(buf):
        if field == 1:  # dims
            if wt == 2:
                dims.extend(_decode_packed_varints(val))
            else:
                dims.append(_to_signed_i64(val))
        elif field == 2:  # data_type
            dtype_id = int(val)
        elif field == 4:  # float_data
            if wt == 2:
                float_data.extend(np.frombuffer(val, dtype="<f4").tolist())
            else:
                float_data.append(struct.unpack("<f", val)[0])
        elif field == 5:  # int32_data
            if wt == 2:
                int32_data.extend(_decode_packed_varints(val))
            else:
                int32_data.append(_to_signed_i64(val))
        elif field == 7:  # int64_data
            if wt == 2:
                int64_data.extend(_decode_packed_varints(val))
            else:
                int64_data.append(_to_signed_i64(val))
        elif field == 8:  # name
            name = bytes(val).decode("utf-8")
        elif field == 9:  # raw_data
            raw_data = bytes(val)
        elif field == 10:  # double_data
            if wt == 2:
                double_data.extend(np.frombuffer(val, dtype="<f8").tolist())
            else:
                double_data.append(struct.unpack("<d", val)[0])

    if dtype_id not in _ONNX_DTYPES:
        raise ValueError(f"Unsupported ONNX tensor dtype {dtype_id} on {name!r}")
    np_dtype, _ = _ONNX_DTYPES[dtype_id]
    shape = tuple(dims)
    if raw_data is not None and len(raw_data) > 0:
        arr = np.frombuffer(raw_data, dtype=np_dtype).copy().reshape(shape)
    elif float_data:
        arr = np.asarray(float_data, dtype=np_dtype).reshape(shape)
    elif int64_data:
        arr = np.asarray(int64_data, dtype=np_dtype).reshape(shape)
    elif int32_data:
        arr = np.asarray(int32_data, dtype=np_dtype).reshape(shape)
    elif double_data:
        arr = np.asarray(double_data, dtype=np_dtype).reshape(shape)
    else:
        arr = np.empty(shape, dtype=np_dtype)
    return name, arr


def _parse_attr_proto(buf: memoryview) -> tuple[str, object]:
    name = ""
    atype = 0
    f_val: float = 0.0
    i_val: int = 0
    s_val: str = ""
    t_val: np.ndarray | None = None
    ints: list[int] = []
    floats: list[float] = []

    for field, wt, val in _iter_fields(buf):
        if field == 1:
            name = bytes(val).decode("utf-8")
        elif field == 2:  # f
            f_val = struct.unpack("<f", val)[0]
        elif field == 3:  # i
            i_val = _to_signed_i64(val)
        elif field == 4:  # s
            s_val = bytes(val).decode("utf-8", errors="replace")
        elif field == 5:  # t
            _, t_val = _parse_tensor_proto(val)
        elif field == 7:  # floats
            if wt == 2:
                floats.extend(np.frombuffer(val, dtype="<f4").tolist())
            else:
                floats.append(struct.unpack("<f", val)[0])
        elif field == 8:  # ints
            if wt == 2:
                ints.extend(_decode_packed_varints(val))
            else:
                ints.append(_to_signed_i64(val))
        elif field == 20:  # type
            atype = int(val)

    if atype == 1:
        return name, f_val
    if atype == 2:
        return name, i_val
    if atype == 3:
        return name, s_val
    if atype == 4:
        return name, t_val
    if atype == 6:
        return name, tuple(floats)
    if atype == 7:
        return name, tuple(ints)
    return name, None


@dataclass
class _Node:
    op: str
    inputs: list[str]
    outputs: list[str]
    name: str
    attrs: dict[str, object]


def _parse_node_proto(buf: memoryview) -> _Node:
    inputs: list[str] = []
    outputs: list[str] = []
    name = ""
    op = ""
    attrs: dict[str, object] = {}
    for field, _wt, val in _iter_fields(buf):
        if field == 1:
            inputs.append(bytes(val).decode("utf-8"))
        elif field == 2:
            outputs.append(bytes(val).decode("utf-8"))
        elif field == 3:
            name = bytes(val).decode("utf-8")
        elif field == 4:
            op = bytes(val).decode("utf-8")
        elif field == 5:
            aname, aval = _parse_attr_proto(val)
            attrs[aname] = aval
    return _Node(op=op, inputs=inputs, outputs=outputs, name=name, attrs=attrs)


def _parse_value_info_name(buf: memoryview) -> str:
    for field, _wt, val in _iter_fields(buf):
        if field == 1:
            return bytes(val).decode("utf-8")
    return ""


def _parse_onnx_graph(data: bytes) -> tuple[list[str], list[str], dict[str, np.ndarray], list[_Node]]:
    mv = memoryview(data)
    graph_buf = None
    for field, _wt, val in _iter_fields(mv):
        if field == 7:
            graph_buf = val
            break
    if graph_buf is None:
        raise ValueError("cleanup ONNX model has no graph")

    nodes: list[_Node] = []
    inits: dict[str, np.ndarray] = {}
    inputs: list[str] = []
    outputs: list[str] = []
    for field, _wt, val in _iter_fields(graph_buf):
        if field == 1:
            nodes.append(_parse_node_proto(val))
        elif field == 5:
            tname, arr = _parse_tensor_proto(val)
            inits[tname] = arr
        elif field == 11:
            inputs.append(_parse_value_info_name(val))
        elif field == 12:
            outputs.append(_parse_value_info_name(val))
    real_inputs = [name for name in inputs if name not in inits]
    return real_inputs, outputs, inits, nodes


# --- Weight-Only INT8 Folding & Dead-Node Pruning (exact port of Hex onnx/model.rs) ---

def _dequantize_weight(
    w_q: np.ndarray,
    w_zp: np.ndarray | None,
    w_scale: np.ndarray,
) -> np.ndarray | None:
    if w_q.ndim != 2:
        return None
    cols = w_q.shape[1]
    scale = w_scale.astype(np.float32, copy=False).reshape(-1)
    zp = np.zeros(1, dtype=np.float32) if w_zp is None else w_zp.astype(np.float32, copy=False).reshape(-1)
    if scale.size not in (1, cols) or zp.size not in (1, cols):
        return None
    return (w_q.astype(np.float32) - zp) * scale


def _match_quant_matmul(
    nodes: list[_Node],
    inits: dict[str, np.ndarray],
    producers: dict[str, int],
    cast_out: str,
    scales_out: str,
) -> tuple[str, str, str | None, str] | None:
    cast_idx = producers.get(cast_out)
    if cast_idx is None:
        return None
    cast = nodes[cast_idx]
    if cast.op != "Cast" or len(cast.inputs) != 1:
        return None

    mmi_idx = producers.get(cast.inputs[0])
    if mmi_idx is None:
        return None
    mmi = nodes[mmi_idx]
    if mmi.op != "MatMulInteger" or len(mmi.inputs) < 3:
        return None

    dql_idx = producers.get(mmi.inputs[0])
    if dql_idx is None:
        return None
    dql = nodes[dql_idx]
    if dql.op != "DynamicQuantizeLinear" or len(dql.inputs) != 1 or len(dql.outputs) != 3:
        return None
    if mmi.inputs[0] != dql.outputs[0] or mmi.inputs[2] != dql.outputs[2]:
        return None

    scales_idx = producers.get(scales_out)
    if scales_idx is None:
        return None
    scales_mul = nodes[scales_idx]
    if scales_mul.op != "Mul" or len(scales_mul.inputs) != 2:
        return None
    if scales_mul.inputs[0] == dql.outputs[1]:
        w_scale_name = scales_mul.inputs[1]
    elif scales_mul.inputs[1] == dql.outputs[1]:
        w_scale_name = scales_mul.inputs[0]
    else:
        return None

    w_q_name = mmi.inputs[1]
    w_zp_name = mmi.inputs[3] if len(mmi.inputs) >= 4 and mmi.inputs[3] else None
    if w_q_name not in inits or w_scale_name not in inits:
        return None
    if w_zp_name is not None and w_zp_name not in inits:
        return None
    return dql.inputs[0], w_q_name, w_zp_name, w_scale_name


def fold_dynamic_matmuls(
    nodes: list[_Node],
    inits: dict[str, np.ndarray],
    outputs: list[str],
) -> tuple[list[_Node], dict[str, np.ndarray], int]:
    """Fold ``DynamicQuantizeLinear -> MatMulInteger -> Cast -> Mul`` into FP32 ``MatMul``."""
    producers: dict[str, int] = {}
    for idx, node in enumerate(nodes):
        for out in node.outputs:
            producers[out] = idx

    replacements: dict[int, _Node] = {}
    deq_cache: dict[tuple[str, str | None, str], str] = {}
    new_inits = dict(inits)

    for idx, node in enumerate(nodes):
        if node.op != "Mul" or len(node.inputs) != 2 or len(node.outputs) != 1:
            continue
        matched = _match_quant_matmul(nodes, inits, producers, node.inputs[0], node.inputs[1])
        if matched is None:
            matched = _match_quant_matmul(nodes, inits, producers, node.inputs[1], node.inputs[0])
        if matched is None:
            continue
        x_f32, w_q_name, w_zp_name, w_scale_name = matched
        key = (w_q_name, w_zp_name, w_scale_name)
        w_name = deq_cache.get(key)
        if w_name is None:
            deq = _dequantize_weight(
                inits[w_q_name],
                inits[w_zp_name] if w_zp_name is not None else None,
                inits[w_scale_name],
            )
            if deq is None:
                continue
            w_name = f"{w_q_name}__dequant_f32"
            new_inits[w_name] = deq
            deq_cache[key] = w_name
        replacements[idx] = _Node(
            op="MatMul",
            inputs=[x_f32, w_name],
            outputs=list(node.outputs),
            name=f"{node.name}__f32",
            attrs={},
        )

    folded = len(replacements)
    if folded:
        updated = [replacements.get(i, node) for i, node in enumerate(nodes)]
    else:
        updated = list(nodes)

    # Prune dead nodes & initializers backward from graph outputs.
    live: set[str] = set(outputs)
    keep = [False] * len(updated)
    for idx in range(len(updated) - 1, -1, -1):
        if any(out in live for out in updated[idx].outputs):
            keep[idx] = True
            for inp in updated[idx].inputs:
                if inp:
                    live.add(inp)
    pruned_nodes = [node for node, k in zip(updated, keep) if k]
    pruned_inits = {name: arr for name, arr in new_inits.items() if name in live}
    return pruned_nodes, pruned_inits, folded


# --- Compiled PyTorch CPU Evaluator ---

def _dequantize_linear_torch(x: torch.Tensor, scale: torch.Tensor, zp: torch.Tensor | None) -> torch.Tensor:
    xf = x.to(torch.float32)
    if zp is not None:
        xf = xf - zp.to(torch.float32)
    return xf * scale.to(torch.float32)


def _apply_slice(data: torch.Tensor, starts: torch.Tensor, ends: torch.Tensor,
                 axes: torch.Tensor | None, steps: torch.Tensor | None) -> torch.Tensor:
    rank = data.ndim
    s_list = starts.reshape(-1).tolist()
    e_list = ends.reshape(-1).tolist()
    a_list = list(range(len(s_list))) if axes is None else [int(a) % rank for a in axes.reshape(-1).tolist()]
    st_list = [1] * len(s_list) if steps is None else [int(s) for s in steps.reshape(-1).tolist()]

    slices: list[slice] = [slice(None)] * rank
    neg_flip_axes: list[int] = []
    for axis, start, end, step in zip(a_list, s_list, e_list, st_list):
        dim = data.shape[axis]
        start = int(start)
        end = int(end)
        if step > 0:
            s = max(0, min(dim, start + dim if start < 0 else start))
            e = max(0, min(dim, end + dim if end < 0 else end))
            slices[axis] = slice(s, e, step)
        else:
            # PyTorch does not support negative slice steps directly; flip axis.
            s = max(-1, min(dim - 1, start + dim if start < 0 else start))
            e = max(-1, min(dim - 1, end + dim if end < 0 else end))
            # Convert descending indices [s, s+step, ... > e] to flipped forward slice.
            fs = (dim - 1) - s
            fe = (dim - 1) - e
            slices[axis] = slice(fs, fe, -step)
            neg_flip_axes.append(axis)
    if neg_flip_axes:
        data = torch.flip(data, dims=neg_flip_axes)
    return data[tuple(slices)]


class OnnxCleanupModel:
    """Loaded, weight-folded CleanupTaggerV3.1 ONNX graph running on PyTorch CPU."""

    def __init__(
        self,
        model_path: Path,
        *,
        expected_folds: int | None = None,
        head_outputs: tuple[str, ...] = HEAD_OUTPUTS,
        head_widths: tuple[int, ...] = HEAD_WIDTHS,
    ):
        raw_bytes = model_path.read_bytes()
        inputs, outputs, inits, nodes = _parse_onnx_graph(raw_bytes)
        if "input_ids" not in inputs:
            raise ValueError("cleanup ONNX model missing input_ids input")
        if any(name not in ("input_ids", "attention_mask") for name in inputs):
            raise ValueError(f"cleanup ONNX model has unexpected inputs: {inputs}")
        for name in head_outputs:
            if name not in outputs:
                raise ValueError(f"cleanup ONNX model missing output {name!r}")

        nodes, inits, folded = fold_dynamic_matmuls(nodes, inits, list(head_outputs))
        if expected_folds is not None and folded != expected_folds:
            raise ValueError(f"cleanup ONNX folded {folded} projections, expected {expected_folds}")

        def _to_tensor(arr: np.ndarray) -> torch.Tensor:
            return torch.from_numpy(arr if arr.ndim == 0 else np.ascontiguousarray(arr))

        # Lift Constant nodes and constant DequantizeLinear nodes into the static tensor table.
        constants: dict[str, torch.Tensor] = {
            name: _to_tensor(arr) for name, arr in inits.items()
        }
        exec_nodes: list[_Node] = []
        for node in nodes:
            if node.op == "Constant":
                val = node.attrs.get("value")
                if not isinstance(val, np.ndarray):
                    raise ValueError(f"Constant node {node.name!r} missing tensor value")
                constants[node.outputs[0]] = _to_tensor(val)
                continue
            if node.op == "DequantizeLinear" and all((not inp) or (inp in constants) for inp in node.inputs):
                x = constants[node.inputs[0]]
                sc = constants[node.inputs[1]]
                zp = constants[node.inputs[2]] if len(node.inputs) >= 3 and node.inputs[2] else None
                constants[node.outputs[0]] = _dequantize_linear_torch(x, sc, zp)
                continue
            exec_nodes.append(node)

        # Validate every remaining op up front so unsupported graphs fail fast at load.
        supported = {
            "Abs", "Add", "And", "Cast", "Concat", "ConstantOfShape", "Cos",
            "DequantizeLinear", "Div", "Equal", "Erf", "Expand", "Flatten",
            "Gather", "GreaterOrEqual", "LayerNormalization", "LessOrEqual",
            "MatMul", "Mul", "Neg", "Range", "Reshape", "Shape", "Sin",
            "Slice", "Softmax", "Split", "Squeeze", "Sub", "Transpose",
            "Unsqueeze", "Where",
        }
        unknown = {node.op for node in exec_nodes if node.op not in supported}
        if unknown:
            raise ValueError(f"Unsupported ONNX ops in cleanup model: {sorted(unknown)}")

        # Compute last-use step for each intermediate tensor to release buffers promptly.
        last_use: dict[str, int] = {}
        for step, node in enumerate(exec_nodes):
            for inp in node.inputs:
                if inp and inp not in constants:
                    last_use[inp] = step
        for out in head_outputs:
            last_use[out] = len(exec_nodes)
        free_after: list[list[str]] = [[] for _ in exec_nodes]
        for tensor_name, step in last_use.items():
            if 0 <= step < len(exec_nodes):
                free_after[step].append(tensor_name)

        self.has_attention_mask = "attention_mask" in inputs
        self.head_outputs = head_outputs
        self.head_widths = head_widths
        self.folded_matmuls = folded
        self._constants = constants
        self._nodes = exec_nodes
        self._free_after = free_after

    def run_heads(self, input_ids: list[int]) -> tuple[np.ndarray, ...]:
        count = len(input_ids)
        if count == 0:
            raise ValueError("cleanup model was given no tokens")
        env: dict[str, torch.Tensor] = dict(self._constants)
        env["input_ids"] = torch.tensor([input_ids], dtype=torch.int64)
        if self.has_attention_mask:
            env["attention_mask"] = torch.ones((1, count), dtype=torch.int64)

        with torch.inference_mode():
            for step, node in enumerate(self._nodes):
                op = node.op
                ins = [env[name] if name else None for name in node.inputs]
                attrs = node.attrs

                if op == "MatMul":
                    res = torch.matmul(ins[0], ins[1])
                elif op == "Add":
                    res = ins[0] + ins[1]
                elif op == "Sub":
                    res = ins[0] - ins[1]
                elif op == "Mul":
                    res = ins[0] * ins[1]
                elif op == "Div":
                    a, b = ins[0], ins[1]
                    res = torch.div(a, b, rounding_mode="trunc") if not a.is_floating_point() and not b.is_floating_point() else (a / b)
                elif op == "Neg":
                    res = -ins[0]
                elif op == "Abs":
                    res = torch.abs(ins[0])
                elif op == "Sin":
                    res = torch.sin(ins[0])
                elif op == "Cos":
                    res = torch.cos(ins[0])
                elif op == "Erf":
                    res = torch.erf(ins[0])
                elif op == "And":
                    res = torch.logical_and(ins[0], ins[1])
                elif op == "Equal":
                    res = torch.eq(ins[0], ins[1])
                elif op == "GreaterOrEqual":
                    res = torch.ge(ins[0], ins[1])
                elif op == "LessOrEqual":
                    res = torch.le(ins[0], ins[1])
                elif op == "Where":
                    res = torch.where(ins[0].to(torch.bool), ins[1], ins[2])
                elif op == "Cast":
                    to_id = int(attrs["to"])
                    _, td = _ONNX_DTYPES[to_id]
                    res = ins[0].to(td)
                elif op == "Shape":
                    res = torch.tensor(list(ins[0].shape), dtype=torch.int64)
                elif op == "Gather":
                    axis = int(attrs.get("axis", 0))
                    data, indices = ins[0], ins[1].to(torch.int64)
                    if axis < 0:
                        axis += data.ndim
                    dim_size = data.shape[axis]
                    if indices.numel() > 0 and int(indices.min().item()) < 0:
                        indices = torch.where(indices < 0, indices + dim_size, indices)
                    if axis == 0:
                        res = data[indices]
                    else:
                        flat = torch.index_select(data, axis, indices.reshape(-1))
                        out_shape = (*data.shape[:axis], *indices.shape, *data.shape[axis + 1:])
                        res = flat.reshape(out_shape)
                elif op == "Unsqueeze":
                    x = ins[0]
                    axes = sorted(
                        a + x.ndim + ins[1].numel() if a < 0 else a
                        for a in ins[1].reshape(-1).tolist()
                    )
                    res = x
                    for ax in axes:
                        res = res.unsqueeze(ax)
                elif op == "Squeeze":
                    x = ins[0]
                    if len(ins) >= 2 and ins[1] is not None:
                        axes = sorted(
                            (a % x.ndim for a in ins[1].reshape(-1).tolist()),
                            reverse=True,
                        )
                        res = x
                        for ax in axes:
                            res = res.squeeze(ax)
                    else:
                        res = x.squeeze()
                elif op == "Reshape":
                    x = ins[0]
                    allowzero = int(attrs.get("allowzero", 0))
                    raw_shape = [int(v) for v in ins[1].reshape(-1).tolist()]
                    if not allowzero:
                        shape = [x.shape[i] if v == 0 else v for i, v in enumerate(raw_shape)]
                    else:
                        shape = raw_shape
                    res = x.reshape(shape)
                elif op == "Flatten":
                    x = ins[0]
                    axis = int(attrs.get("axis", 1))
                    if axis < 0:
                        axis += x.ndim
                    first = 1
                    for d in x.shape[:axis]:
                        first *= d
                    res = x.reshape(first, -1)
                elif op == "Transpose":
                    perm = attrs.get("perm")
                    if perm is None:
                        res = ins[0].permute(*reversed(range(ins[0].ndim)))
                    else:
                        res = ins[0].permute(*perm)
                elif op == "Concat":
                    axis = int(attrs.get("axis", 0))
                    res = torch.cat(ins, dim=axis)
                elif op == "Slice":
                    res = _apply_slice(
                        ins[0],
                        ins[1],
                        ins[2],
                        ins[3] if len(ins) >= 4 else None,
                        ins[4] if len(ins) >= 5 else None,
                    )
                elif op == "Expand":
                    target_shape = [int(v) for v in ins[1].reshape(-1).tolist()]
                    b_shape = list(torch.broadcast_shapes(ins[0].shape, tuple(target_shape)))
                    res = ins[0].expand(b_shape)
                elif op == "ConstantOfShape":
                    shape = [int(v) for v in ins[0].reshape(-1).tolist()]
                    val_arr = attrs.get("value")
                    if isinstance(val_arr, np.ndarray) and val_arr.size > 0:
                        fill = val_arr.reshape(-1)[0].item()
                        td = torch.from_numpy(val_arr).dtype
                        res = torch.full(shape, fill, dtype=td)
                    else:
                        res = torch.zeros(shape, dtype=torch.float32)
                elif op == "Range":
                    start = ins[0].item()
                    limit = ins[1].item()
                    delta = ins[2].item()
                    res = torch.arange(start, limit, delta, dtype=ins[0].dtype)
                elif op == "Softmax":
                    axis = int(attrs.get("axis", -1))
                    res = torch.softmax(ins[0], dim=axis)
                elif op == "LayerNormalization":
                    x, scale = ins[0], ins[1]
                    bias = ins[2] if len(ins) >= 3 else None
                    axis = int(attrs.get("axis", -1))
                    eps = float(attrs.get("epsilon", 1e-5))
                    if axis < 0:
                        axis += x.ndim
                    norm_shape = tuple(x.shape[axis:])
                    res = torch.nn.functional.layer_norm(x, norm_shape, weight=scale, bias=bias, eps=eps)
                elif op == "DequantizeLinear":
                    res = _dequantize_linear_torch(ins[0], ins[1], ins[2] if len(ins) >= 3 else None)
                elif op == "Split":
                    axis = int(attrs.get("axis", 0))
                    if len(ins) >= 2 and ins[1] is not None:
                        sizes = [int(v) for v in ins[1].reshape(-1).tolist()]
                        parts = torch.split(ins[0], sizes, dim=axis)
                    else:
                        parts = torch.chunk(ins[0], len(node.outputs), dim=axis)
                    for name, part in zip(node.outputs, parts):
                        if name:
                            env[name] = part
                    for dead in self._free_after[step]:
                        env.pop(dead, None)
                    continue
                else:
                    raise RuntimeError(f"Unsupported ONNX op {op!r}")

                env[node.outputs[0]] = res
                for dead in self._free_after[step]:
                    env.pop(dead, None)

        results: list[np.ndarray] = []
        for name, width in zip(self.head_outputs, self.head_widths):
            tensor = env[name]
            if tuple(tensor.shape) != (1, count, width):
                raise RuntimeError(f"cleanup ONNX head {name!r} has shape {tuple(tensor.shape)}, expected (1, {count}, {width})")
            arr = tensor[0].to(torch.float32).contiguous().numpy().copy()
            if not np.isfinite(arr).all():
                raise RuntimeError("cleanup ONNX model returned non-finite logits")
            results.append(arr)
        return tuple(results)
