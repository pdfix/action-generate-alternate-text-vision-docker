import ctypes
from typing import Optional

from pdfixsdk import (
    PdfDevRect,
    PdfDoc,
    PdfImageParams,
    Pdfix,
    PdfPage,
    PdfPageRenderParams,
    PdfPageView,
    PdfRect,
    PsImage,
    PsMemoryStream,
    kImageDIBFormatArgb,
    kImageFormatJpg,
    kRotate0,
)
from PIL import Image

from exceptions import PdfixFailedToRenderException

# Largest brightness difference (0-255) still counted as one colour area
BLANK_BRIGHTNESS_RANGE: int = 8
# Brightness of a blank image that is described as white or black
WHITE_BRIGHTNESS: int = 240
BLACK_BRIGHTNESS: int = 15


def render_part_of_page(pdfix: Pdfix, doc: PdfDoc, page_num: int, bbox: PdfRect, zoom: float) -> bytearray:
    """
    Render part of PDF page into image.

    Args:
        pdfix (Pdfix): Pdfix SDK.
        doc (PdfDox): PDF document.
        page_num (int): Page number.
        bbox (PdfRect): Bounding box.
        zoom (float): Render at zoom level.

    Returns:
        Rendered image data in bytearray.
    """
    page: Optional[PdfPage] = doc.AcquirePage(page_num)
    if page is None:
        raise PdfixFailedToRenderException(pdfix, "Unable to acquire the page")

    try:
        page_view: Optional[PdfPageView] = page.AcquirePageView(zoom, kRotate0)
        if page_view is None:
            raise PdfixFailedToRenderException(pdfix, "Unable to acquire page view")

        try:
            rect: PdfDevRect = page_view.RectToDevice(bbox)

            # render content
            render_params: PdfPageRenderParams = PdfPageRenderParams()
            render_params.matrix = page_view.GetDeviceMatrix()
            render_params.clip_box = bbox
            ps_image: Optional[PsImage] = pdfix.CreateImage(
                rect.right - rect.left,
                rect.bottom - rect.top,
                kImageDIBFormatArgb,
            )
            if ps_image is None:
                raise PdfixFailedToRenderException(pdfix, "Unable to create the image")

            render_params.image = ps_image

            try:
                if not page.DrawContent(render_params):
                    raise PdfixFailedToRenderException(pdfix, "Unable to draw the content")

                # save image to stream and data
                memory_stream: Optional[PsMemoryStream] = pdfix.CreateMemStream()
                if memory_stream is None:
                    raise PdfixFailedToRenderException(pdfix, "Unable to create memory stream")

                try:
                    img_params: PdfImageParams = PdfImageParams()
                    img_params.format = kImageFormatJpg

                    if not render_params.image.SaveToStream(memory_stream, img_params):
                        raise PdfixFailedToRenderException(pdfix, "Unable to save the image to the stream")

                    data: bytearray = bytearray(memory_stream.GetSize())
                    raw_data: ctypes.Array[ctypes.c_ubyte] = (ctypes.c_ubyte * len(data)).from_buffer(data)
                    memory_stream.Read(0, raw_data, len(data))

                except Exception:
                    raise
                finally:
                    memory_stream.Destroy()
            except Exception:
                raise
            finally:
                render_params.image.Destroy()
        except Exception:
            raise
        finally:
            page_view.Release()
    except Exception:
        raise
    finally:
        page.Release()

    return data


def describe_blank_image(image_path: str) -> str:
    """
    Describe an image that is one colour area, for example an empty white figure.

    Args:
        image_path (str): Path to image file.

    Returns:
        Description like "Blank white image", or empty string when the image has content.
    """
    with Image.open(image_path) as image:
        darkest_value: int = 0
        lightest_value: int = 0
        # Single band gives a pair of numbers (int in practice, float in the stubs), several bands a pair per band
        extrema: tuple[float, float] | tuple[tuple[int, int], ...] = image.convert("L").getextrema()
        if isinstance(extrema[0], float | int):
            darkest_value = int(extrema[0])
        else:
            darkest_value = extrema[0][0]
        if isinstance(extrema[1], float | int):
            lightest_value = int(extrema[1])
        else:
            lightest_value = extrema[0][1]

    if lightest_value - darkest_value > BLANK_BRIGHTNESS_RANGE:
        return ""
    if darkest_value >= WHITE_BRIGHTNESS:
        return "Blank white image"
    if lightest_value <= BLACK_BRIGHTNESS:
        return "Blank black image"
    return "Blank single-color image"
