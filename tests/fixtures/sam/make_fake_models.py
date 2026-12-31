"""Build the tiny stand-in Segment Anything models the smart-polygon tests use.

    pip install onnx && python tests/fixtures/sam/make_fake_models.py

They have the real models' inputs and outputs, so preprocessing, prompt scaling and mask
post-processing are exercised for real. The decoder answers every click with a disk of radius
20 low-resolution pixels (80 px at SAM's 1024 px scale) centred on the first point.
"""
from pathlib import Path

import onnx
from onnx import TensorProto, helper

HERE = Path(__file__).resolve().parent
OPSET = [helper.make_opsetid('', 17)]


def const(name, values, dims=None, dtype=TensorProto.FLOAT):
    return helper.make_node('Constant', [], [name], value=helper.make_tensor(name + '_v', dtype, [len(values)] if dims is None else dims, values))


def encoder():
    # Normalized, padded NCHW input, like an encoder exported without --use-preprocess.
    image = helper.make_tensor_value_info('image', TensorProto.FLOAT, [1, 3, 1024, 1024])
    out = helper.make_tensor_value_info('image_embeddings', TensorProto.FLOAT, [1, 3, 64, 64])
    pool = helper.make_node('AveragePool', ['image'], ['image_embeddings'], kernel_shape=[16, 16], strides=[16, 16])
    graph = helper.make_graph([pool], 'fake_sam_encoder', [image], [out])
    return helper.make_model(graph, opset_imports=OPSET)


def decoder():
    inputs = [
        helper.make_tensor_value_info('image_embeddings', TensorProto.FLOAT, [1, 3, 64, 64]),
        helper.make_tensor_value_info('point_coords', TensorProto.FLOAT, [1, None, 2]),
        helper.make_tensor_value_info('point_labels', TensorProto.FLOAT, [1, None]),
        helper.make_tensor_value_info('mask_input', TensorProto.FLOAT, [1, 1, 256, 256]),
        helper.make_tensor_value_info('has_mask_input', TensorProto.FLOAT, [1]),
        helper.make_tensor_value_info('orig_im_size', TensorProto.FLOAT, [2]),
    ]
    outputs = [
        helper.make_tensor_value_info('masks', TensorProto.FLOAT, [1, 1, 256, 256]),
        helper.make_tensor_value_info('iou_predictions', TensorProto.FLOAT, [1, 1]),
        helper.make_tensor_value_info('low_res_masks', TensorProto.FLOAT, [1, 1, 256, 256]),
    ]
    nodes = [
        const('zero', [0], dtype=TensorProto.INT64), const('one', [1], dtype=TensorProto.INT64),
        const('two', [2], dtype=TensorProto.INT64), const('axis1', [1], dtype=TensorProto.INT64),
        const('axis2', [2], dtype=TensorProto.INT64),
        # First point, scaled from 1024 px to the 256 px low-resolution grid.
        helper.make_node('Slice', ['point_coords', 'zero', 'one', 'axis1'], ['first']),
        helper.make_node('Slice', ['first', 'zero', 'one', 'axis2'], ['fx']),
        helper.make_node('Slice', ['first', 'one', 'two', 'axis2'], ['fy']),
        const('quarter', [.25], []), helper.make_node('Mul', ['fx', 'quarter'], ['px0']),
        helper.make_node('Mul', ['fy', 'quarter'], ['py0']),
        const('shape4', [1, 1, 1, 1], [4], TensorProto.INT64),
        helper.make_node('Reshape', ['px0', 'shape4'], ['px']), helper.make_node('Reshape', ['py0', 'shape4'], ['py']),
        const('start', [0.5], []), const('limit', [256.5], []), const('step', [1.], []),
        helper.make_node('Range', ['start', 'limit', 'step'], ['grid']),
        const('row', [1, 1, 1, 256], [4], TensorProto.INT64), const('col', [1, 1, 256, 1], [4], TensorProto.INT64),
        helper.make_node('Reshape', ['grid', 'row'], ['gx']), helper.make_node('Reshape', ['grid', 'col'], ['gy']),
        helper.make_node('Sub', ['gx', 'px'], ['dx']), helper.make_node('Sub', ['gy', 'py'], ['dy']),
        helper.make_node('Mul', ['dx', 'dx'], ['dx2']), helper.make_node('Mul', ['dy', 'dy'], ['dy2']),
        helper.make_node('Add', ['dx2', 'dy2'], ['d2']), const('r2', [400.], []),
        helper.make_node('Sub', ['r2', 'd2'], ['low_res_masks']),
        helper.make_node('Identity', ['low_res_masks'], ['masks']),
        const('iou_flat', [.9], [1, 1]), helper.make_node('Identity', ['iou_flat'], ['iou_predictions']),
    ]
    graph = helper.make_graph(nodes, 'fake_sam_decoder', inputs, outputs)
    return helper.make_model(graph, opset_imports=OPSET)


if __name__ == '__main__':
    for name, model in (('fake.encoder.onnx', encoder()), ('fake.decoder.onnx', decoder())):
        model.ir_version = 8
        onnx.checker.check_model(model)
        onnx.save(model, HERE / name)
        print(name, (HERE / name).stat().st_size, 'bytes')
