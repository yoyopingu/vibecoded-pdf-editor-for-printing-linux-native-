"""The image-separation shortcut must not guess press colour or transparency."""
import os
import tempfile
from unittest.mock import patch

import pikepdf
from PIL import Image, ImageCms

from tools.panels import _images


def _images_pdf(path, count):
    with pikepdf.new() as pdf:
        page = pdf.add_blank_page()
        xobjects = pikepdf.Dictionary()
        for index in range(count):
            image = pdf.make_stream(bytes([30, 70, 120]) * 4)
            image.Type = pikepdf.Name.XObject
            image.Subtype = pikepdf.Name.Image
            image.Width = image.Height = 2
            image.BitsPerComponent = 8
            image.ColorSpace = pikepdf.Name.DeviceRGB
            xobjects[f"/Im{index}"] = image
        page.Resources = pikepdf.Dictionary(XObject=xobjects)
        pdf.save(path)


def test_uncertain_profiles_and_transparency_are_not_preconverted():
    with tempfile.TemporaryDirectory() as root:
        source = os.path.join(root, "input.pdf")
        target = os.path.join(root, "output.pdf")
        _images_pdf(source, 5)
        with pikepdf.open(source, allow_overwriting_input=True) as pdf:
            images = pdf.pages[0].Resources.XObject
            images.Im0.ColorSpace = pikepdf.Array([
                pikepdf.Name.CalRGB, pikepdf.Dictionary(WhitePoint=[1, 1, 1])])
            profile = pdf.make_stream(b"not an ICC profile")
            profile.N = 3
            images.Im1.ColorSpace = pikepdf.Array([pikepdf.Name.ICCBased, profile])
            images.Im2.Mask = pikepdf.Array([0, 50, 0, 100, 0, 150])
            mask = pdf.make_stream(bytes([255]) * 4)
            mask.Type, mask.Subtype = pikepdf.Name.XObject, pikepdf.Name.Image
            mask.Width = mask.Height = 2
            mask.BitsPerComponent = 8
            mask.ColorSpace = pikepdf.Name.DeviceGray
            images.Im3.SMask = mask
            images.Im4.SMaskInData = 1
            pdf.save(source)

        # A target is required to enter the optimization, but none of these
        # five images should reach the transform or be modified.
        def open_profile(path):
            if path == "unused.icc":
                return object()
            raise OSError("invalid embedded profile")

        with patch.object(ImageCms, "getOpenProfile", side_effect=open_profile), \
             patch.object(ImageCms, "buildTransform") as build:
            converted, skipped = _images.to_cmyk(source, target, "unused.icc")
        assert converted == 0 and skipped == 3
        assert not build.called
        with pikepdf.open(target) as pdf:
            images = pdf.pages[0].Resources.XObject
            assert images.Im0.ColorSpace[0] == pikepdf.Name.CalRGB
            assert images.Im1.ColorSpace[0] == pikepdf.Name.ICCBased
            assert "/Mask" in images.Im2 and "/SMask" in images.Im3
            assert images.Im4.SMaskInData == 1


def test_transform_cache_is_keyed_by_profile_identity():
    with tempfile.TemporaryDirectory() as root:
        source = os.path.join(root, "input.pdf")
        target = os.path.join(root, "output.pdf")
        _images_pdf(source, 3)
        profiles = [(('profile', b'a'), object()),
                    (('profile', b'b'), object()),
                    (('profile', b'a'), object())]
        transforms = []

        def build(source_profile, *_args, **_kwargs):
            transform = object()
            transforms.append((source_profile, transform))
            return transform

        used = []
        def convert(image, transform):
            used.append(transform)
            return Image.new("CMYK", image.size)

        with patch.object(_images, "_source_profile", side_effect=profiles), \
             patch.object(ImageCms, "getOpenProfile", return_value=object()), \
             patch.object(ImageCms, "buildTransform", side_effect=build), \
             patch.object(ImageCms, "applyTransform", side_effect=convert):
            converted, skipped = _images.to_cmyk(source, target, "unused.icc")
        assert (converted, skipped) == (3, 0)
        assert len(transforms) == 2
        assert used == [transforms[0][1], transforms[1][1], transforms[0][1]]


def test_resource_default_rgb_is_left_to_ghostscript():
    with tempfile.TemporaryDirectory() as root:
        source = os.path.join(root, "input.pdf")
        target = os.path.join(root, "output.pdf")
        _images_pdf(source, 1)
        with pikepdf.open(source, allow_overwriting_input=True) as pdf:
            pdf.pages[0].Resources.ColorSpace = pikepdf.Dictionary(
                DefaultRGB=pikepdf.Array([
                    pikepdf.Name.CalRGB, pikepdf.Dictionary(WhitePoint=[1, 1, 1])]))
            pdf.save(source)
        with patch.object(ImageCms, "getOpenProfile", return_value=object()), \
             patch.object(ImageCms, "buildTransform") as build:
            assert _images.to_cmyk(source, target, "unused.icc") == (0, 1)
        assert not build.called
        with pikepdf.open(target) as pdf:
            assert pdf.pages[0].Resources.XObject.Im0.ColorSpace == pikepdf.Name.DeviceRGB


def test_default_colour_scan_observes_cancellation():
    from tools.jobs import Cancelled

    class Pdf:
        objects = [pikepdf.Dictionary() for _ in range(300)]

    class Report:
        def check(self):
            raise Cancelled()

    try:
        _images._has_default_rgb(Pdf(), Report())
    except Cancelled:
        pass
    else:
        raise AssertionError("the colour-resource scan ignored cancellation")
