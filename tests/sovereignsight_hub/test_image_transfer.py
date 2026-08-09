"""Frame reassembly + image extraction + chunked file-transfer reassembly."""

from __future__ import annotations

from sovereignsight_hub.image_transfer import (
    IMAGE_TYPE_SCREENSHOT_IDENTIFY,
    ImageAssembler,
    MediaFrameReassembler,
    build_file_log_envelope,
    build_image_envelope,
    build_photo_translate_envelope,
    classify_envelope,
    iter_completed_images,
    parse_file_log_bin_data,
    parse_image_data,
)
from sovereignsight_hub.media_source import fragment_payload


def test_frame_reassembler_single_fragment_passthrough():
    r = MediaFrameReassembler()
    assert r.add(packet_id=1, total_packets=1, current_packet=0, payload=b"whole") == b"whole"


def test_frame_reassembler_joins_in_order():
    r = MediaFrameReassembler()
    assert r.add(packet_id=9, total_packets=3, current_packet=0, payload=b"aa") is None
    assert r.add(packet_id=9, total_packets=3, current_packet=2, payload=b"cc") is None
    assert r.add(packet_id=9, total_packets=3, current_packet=1, payload=b"bb") == b"aabbcc"


def test_parse_image_data_fields():
    env = build_image_envelope(
        b"JPEGBYTES", image_type=IMAGE_TYPE_SCREENSHOT_IDENTIFY, width=640, height=480
    )
    msg_type, carriers = classify_envelope(env)
    assert msg_type == 1  # MessageType.IMAGE
    rec = parse_image_data(carriers[4])
    assert rec.data == b"JPEGBYTES"
    assert rec.image_type == IMAGE_TYPE_SCREENSHOT_IDENTIFY
    assert rec.type_name == "screenshot"
    assert (rec.width, rec.height) == (640, 480)


def test_screenshot_reassembles_across_many_fragments():
    # A screenshot larger than one fragment: fragment, then reassemble end to end.
    payload = bytes((i * 7) % 256 for i in range(5000))
    env = build_image_envelope(payload, image_type=IMAGE_TYPE_SCREENSHOT_IDENTIFY)
    frames = fragment_payload(env, packet_id=42)
    assert len(frames) > 1  # actually fragmented
    images = list(iter_completed_images(frames))
    assert len(images) == 1
    assert images[0].data == payload
    assert images[0].source == "screenshot"


def test_photo_translate_image_extracted():
    env = build_photo_translate_envelope(b"PHOTOJPEG", target_language="zh-CN")
    image = ImageAssembler().feed(env)
    assert image is not None
    assert image.data == b"PHOTOJPEG"
    assert image.source == "photo_translate"
    assert image.target_language == "zh-CN"


def test_file_log_single_chunk_completes():
    env = build_file_log_envelope(
        b"WHOLEFILE", name="glasses.jpg", total_size=len(b"WHOLEFILE"), timestamp=111
    )
    image = ImageAssembler().feed(env)
    assert image is not None
    assert image.data == b"WHOLEFILE"
    assert image.name == "glasses.jpg"
    assert image.source == "file_log:main"


def test_file_log_multi_chunk_reassembles():
    whole = bytes((i * 3) % 256 for i in range(700))
    parts = [whole[0:250], whole[250:500], whole[500:700]]
    assembler = ImageAssembler()
    results = []
    for part in parts:
        env = build_file_log_envelope(part, name="photo.jpg", total_size=len(whole), timestamp=999)
        results.append(assembler.feed(env))
    # Only the final chunk (which reaches total_size) completes the image.
    assert results[0] is None
    assert results[1] is None
    assert results[2] is not None
    assert results[2].data == whole
    assert assembler.images_completed == 1


def test_file_log_completes_on_is_received_without_total():
    assembler = ImageAssembler()
    a = assembler.feed(build_file_log_envelope(b"part1", name="f.jpg", total_size=0, timestamp=1))
    b = assembler.feed(
        build_file_log_envelope(b"part2", name="f.jpg", total_size=0, timestamp=1, is_received=True)
    )
    assert a is None
    assert b is not None
    assert b.data == b"part1part2"


def test_two_files_interleave_by_key():
    assembler = ImageAssembler()
    # Two distinct files (different timestamps) accumulate independently.
    assembler.feed(build_file_log_envelope(b"AAAA", name="a.jpg", total_size=8, timestamp=1))
    assembler.feed(build_file_log_envelope(b"BB", name="b.jpg", total_size=4, timestamp=2))
    done_a = assembler.feed(
        build_file_log_envelope(b"AAAA", name="a.jpg", total_size=8, timestamp=1)
    )
    done_b = assembler.feed(build_file_log_envelope(b"BB", name="b.jpg", total_size=4, timestamp=2))
    assert done_a is not None and done_a.data == b"AAAAAAAA"
    assert done_b is not None and done_b.data == b"BBBB"


def test_file_log_ble_mcu_carrier():
    env = build_file_log_envelope(
        b"BLEFILE", name="ble.bin", total_size=len(b"BLEFILE"), timestamp=5, ble=True
    )
    rec = parse_file_log_bin_data(classify_envelope(env)[1][39])
    assert rec.name_ble == "ble.bin"
    assert rec.data_ble == b"BLEFILE"
    image = ImageAssembler().feed(env)
    assert image is not None and image.source == "file_log:ble"
