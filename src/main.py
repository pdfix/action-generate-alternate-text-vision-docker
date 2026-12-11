import argparse
import json
import logging
import re
import sys
import tempfile
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from constants import CONFIG_FILE, IMAGE_FILE_EXT_REGEX, SUPPORTED_IMAGE_EXT
from exceptions import (
    EC_ARG_GENERAL,
    MESSAGE_ARG_GENERAL,
    ArgumentInputNotImageException,
    ArgumentInputNotPdfException,
    ArgumentOutputExtensionException,
    ArgumentOutputFolderNotExistsException,
    ArgumentParamsException,
    ArgumentZoomException,
    ExpectedException,
    InvalidRegexOrTemplateException,
)
from image_update import DockerImageContainerUpdateChecker
from logger import get_logger
from params_parser import ParamsParser
from process_image import generate_alt_text_into_txt
from process_pdf import GenerateAltTextsInPdf

logger: logging.Logger = get_logger("app_logger")


def set_arguments(
    parser: argparse.ArgumentParser,
    names: list,
    required_output: bool = True,
    output_help: str = "",
) -> None:
    """
    Set arguments for the parser based on the provided names and options.

    Args:
        parser (argparse.ArgumentParser): The argument parser to set arguments for.
        names (list): List of argument names to set.
        required_output (bool): Whether the output argument is required. Defaults to True.
        output_help (str): Help shown for --output argument. Defaults to "".
    """
    for name in names:
        match name:
            case "input":
                parser.add_argument("--input", "-i", type=str, required=True, help="The input PDF file")
            case "key":
                parser.add_argument("--key", type=str, default="", nargs="?", help="PDFix license key")
            case "model":
                parser.add_argument(
                    "--model",
                    type=str,
                    default="model",
                    help='Path to local model directory. It cannot contain "..". Default value is "model".',
                )
            case "name":
                parser.add_argument("--name", type=str, default="", nargs="?", help="PDFix license name")
            case "output":
                parser.add_argument("--output", "-o", type=str, required=required_output, help=output_help)
            case "password":
                parser.add_argument(
                    "--password", type=str, default="", help="Password to open a password-protected PDF document."
                )
            case "params":
                parser.add_argument(
                    "--params",
                    type=str,
                    required=False,
                    help="Path to JSON file with parameters tag_names, overwrite and zoom (required for PDF → PDF).",
                )


def run_config_subcommand(args) -> None:
    get_pdfix_config(args.output)


def get_pdfix_config(path: str) -> None:
    """
    If Path is not provided, output content of config.
    If Path is provided, copy config to destination path.

    Args:
        path (string): Destination path for config.json file
    """
    config_path: Path = Path(__file__).parent.parent.joinpath(CONFIG_FILE).resolve()

    with open(config_path, "r", encoding="utf-8") as file:
        if path is None:
            print(file.read())
        else:
            with open(path, "w") as out:
                out.write(file.read())


def check_output_file(output_path: str) -> str:
    """
    Check the output file extension and that its folder exists before any processing.

    Args:
        output_path (str): Path to the output PDF or TXT file.

    Returns:
        Output extension, ".pdf" or ".txt", which selects the mode.
    """
    extension: str = Path(output_path).suffix.lower()
    if extension not in (".pdf", ".txt"):
        raise ArgumentOutputExtensionException()

    output_folder: Path = Path(output_path).resolve().parent
    if not output_folder.is_dir():
        raise ArgumentOutputFolderNotExistsException(output_folder.as_posix())

    return extension


def check_input_file(input_path: str, output_extension: str) -> None:
    """
    Check that the input is an existing file of the type the mode needs.

    Args:
        input_path (str): Path to the input PDF or image.
        output_extension (str): ".pdf" for PDF to PDF, ".txt" for image to TXT.
    """
    path: Path = Path(input_path)
    if output_extension == ".pdf":
        if path.suffix.lower() != ".pdf" or not path.is_file():
            raise ArgumentInputNotPdfException(input_path)
    elif not re.search(IMAGE_FILE_EXT_REGEX, input_path, re.IGNORECASE) or not path.is_file():
        raise ArgumentInputNotImageException(input_path)


def read_params(params_path: Optional[str]) -> dict[str, Any]:
    """
    Read the params JSON file into a dictionary of param name and value.

    Args:
        params_path (Optional[str]): Path to params JSON file; PDF → PDF needs it.

    Returns:
        Param values by name.
    """
    if not params_path:
        raise ArgumentParamsException("PDF to PDF needs --params.")
    params_parser = ParamsParser(params_path, [])
    params_parser.parse()
    return params_parser.params


def check_regex_or_template(params: dict[str, Any], name: str) -> Any:
    """
    Selection of tags from params: regex text or template object.

    Args:
        params (dict[str, Any]): Params from the params JSON file.
        name (str): Param name, "tag_names".

    Returns:
        Regex (str) or template (dict).
    """
    try:
        value: Any = params[name]
    except KeyError:
        raise ArgumentParamsException(f"Missing parameter '{name}'.")
    if not isinstance(value, (str, dict)):
        raise InvalidRegexOrTemplateException()
    return value


def check_overwrite(params: dict[str, Any]) -> bool:
    """
    Whether already existing alternate text is overwritten, from params.

    Args:
        params (dict[str, Any]): Params from the params JSON file.

    Returns:
        True to overwrite existing alternate text.
    """
    try:
        value: Any = params["overwrite"]
    except KeyError:
        raise ArgumentParamsException("Missing parameter 'overwrite'.")
    # PDFix Desktop writes JSON true/false; text is accepted for params written by hand
    if isinstance(value, bool):
        return value
    if str(value).lower() in ("yes", "true", "t", "1"):
        return True
    if str(value).lower() in ("no", "false", "f", "0"):
        return False
    raise ArgumentParamsException(f"Parameter 'overwrite' must be true or false, not '{value}'.")


def check_zoom(params: dict[str, Any]) -> float:
    """
    Zoom level for rendering tag areas, from params.

    Args:
        params (dict[str, Any]): Params from the params JSON file.

    Returns:
        Zoom level from 1.0 to 4.0.
    """
    try:
        # PDFix Desktop writes the value as text ("2.0") or as number when the user changes it
        zoom: float = float(params["zoom"])
    except KeyError:
        raise ArgumentParamsException("Missing parameter 'zoom'.")
    except (TypeError, ValueError):
        raise ArgumentParamsException(f"Parameter 'zoom' must be a number, not '{params['zoom']}'.")
    if zoom < 1.0 or zoom > 4.0:
        raise ArgumentZoomException()
    return zoom


# @KA:action pdfix_generate_alternate_text_vision
# @KA:desc Deprecated, replaced by Set Alternate Description (BLIP AI). Writes alternate text to Figure tags of a tagged
# PDF using the Vision (ViT + GPT-2) AI model: the area of every selected tag is rendered as an image, described in one
# short English sentence and saved as the tag's alternate text. The input file is not changed.
# @KA:context Use only if you already work with this action; for new work use Set Alternate Description (BLIP AI). Runs
# locally in Docker and nothing leaves your computer.
# @KA:param input_pdf
# @KA:desc Tagged PDF document. It is only read, never changed.
# @KA:problem "PDF document is password-protected. Remove the password with another action first." (error 30)
# @KA:solution The PDF needs a password to open. Remove the password with another action or in a PDF editor and run the
# action again. From the command line, pass the password with `--password`.
# @KA:param output_pdf
# @KA:desc Where the PDF with the alternate texts is saved, a file with the `.pdf` extension in an existing folder.
# @KA:param overwrite
# @KA:desc When on, tags that already have alternate text get a new one. When off (default), it is kept.
# @KA:param zoom
# @KA:desc Zoom level used to render the area of each tag into an image, from 1.0 to 4.0 (default 2.0).
# @KA:param tag_names
# @KA:desc Which tags get alternate text: a regular expression of tag types (default `Figure`), or a template
# `tag_update`.
# @KA:logic Deprecated action
# @KA:desc This action is deprecated: it is no longer developed and no new version is published. The local alternate
# text generator Set Alternate Description (BLIP AI) replaces it and writes better descriptions, especially of charts,
# logos and composite figures: https://github.com/pdfix/action-generate-alternate-text-blip-large-docker. The project of
# this action stays available at https://github.com/pdfix/action-generate-alternate-text-vision-docker so you can see
# how it works, build an updated image yourself or use it as a base for your own action.
# @KA:problem The description is wrong, too general or says something the figure does not show.
# @KA:solution The Vision model writes short general English captions and is not made for charts, diagrams and logos.
# Use Set Alternate Description (BLIP AI) or write the alternate text manually.
# @KA:action pdfix_generate_alternate_text_from_image_to_text_vision
# @KA:desc Deprecated, replaced by Set Alternate Description from Image (BLIP AI). Describes an image file in one short
# English sentence using the Vision (ViT + GPT-2) AI model and saves it to a text file.
# @KA:context Use only if you already work with this action; for new work use Set Alternate Description from Image (BLIP
# AI). Runs locally in Docker and nothing leaves your computer.
# @KA:param input_jpg
# @KA:desc Image to describe (JPG; the action also accepts JPEG, PNG and BMP).
# @KA:param output_txt
# @KA:desc Text file where the description is saved, a file with the `.txt` extension in an existing folder.
# @KA:param zoom
# @KA:desc Not used for image files.
# @KA:param overwrite
# @KA:desc Not used for image files; the output text file is always overwritten.
# @KA:logic Deprecated action
# @KA:desc This action is deprecated: it is no longer developed and no new version is published. The local alternate
# text generator Set Alternate Description (BLIP AI) replaces it and writes better descriptions, especially of charts,
# logos and composite figures: https://github.com/pdfix/action-generate-alternate-text-blip-large-docker. The project of
# this action stays available at https://github.com/pdfix/action-generate-alternate-text-vision-docker so you can see
# how it works, build an updated image yourself or use it as a base for your own action.
# @KA:problem The description is wrong, too general or says something the figure does not show.
# @KA:solution The Vision model writes short general English captions and is not made for charts, diagrams and logos.
# Use Set Alternate Description (BLIP AI) or write the alternate text manually.
def run_generate_alt_text_subcommand(args) -> None:
    output_extension: str = check_output_file(args.output)
    check_input_file(args.input, output_extension)

    if output_extension == ".txt":
        generate_alt_text_into_txt(args.input, args.output, args.model)
        return

    params: dict[str, Any] = read_params(args.params)
    tag_names: Any = check_regex_or_template(params, "tag_names")
    overwrite: bool = check_overwrite(params)
    zoom: float = check_zoom(params)
    if isinstance(tag_names, dict):
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", suffix=".json") as template_file:
            with open(template_file.name, "w", encoding="utf-8") as template_file_write:
                json.dump(tag_names, template_file_write)
            generate_alt_text_in_pdf(args, Path(template_file.name), overwrite, zoom)
    else:
        generate_alt_text_in_pdf(args, tag_names, overwrite, zoom)


def generate_alt_text_in_pdf(args, regex_template: str | Path, overwrite: bool, zoom: float) -> None:
    """
    Generate alternate texts for selected tags in PDF document.

    Args:
        args: Parsed command line arguments.
        regex_template (str | Path): Regex or path to template JSON for matching tags.
        overwrite (bool): Overwrite already existing alternate text.
        zoom (float): Zoom level for rendering the tag areas.
    """
    processor: GenerateAltTextsInPdf = GenerateAltTextsInPdf(
        args.input,
        args.output,
        args.name,
        args.key,
        overwrite,
        zoom,
        args.model,
        regex_template,
        args.password,
    )
    processor.generate_alt_texts_in_pdf()


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Process a PDF file with Vision to generate alt text",
    )

    subparsers = parser.add_subparsers(title="Commands", dest="command", required=True)

    # Config subparser
    config_subparser = subparsers.add_parser(
        "config",
        help="Extract config file for integration",
    )
    set_arguments(
        config_subparser,
        ["output"],
        False,
        "Output to save the config JSON file. Application output is used if not provided",
    )
    config_subparser.set_defaults(func=run_config_subcommand)

    # Generate alternate text images subparser
    generate_alt_text_help = "Run alternate text description."
    generate_alt_text_help += " Runs in 2 modes. First mode is PDF -> PDF."
    generate_alt_text_help += " Second mode is image file -> TXT."
    generate_alt_text_help += f" Allowed image types: {SUPPORTED_IMAGE_EXT}"
    generate_alt_text_subparser = subparsers.add_parser("generate-alt-text", help=generate_alt_text_help)
    set_arguments(
        generate_alt_text_subparser,
        ["name", "key", "input", "output", "password", "model", "params"],
        True,
        "The output PDF or TXT file",
    )
    generate_alt_text_subparser.set_defaults(func=run_generate_alt_text_subcommand)

    # Parse arguments
    try:
        args = parser.parse_args()
    except ExpectedException as e:
        logger.error(e.message)
        sys.exit(e.error_code)
    except SystemExit as e:
        if e.code != 0:
            logger.error(MESSAGE_ARG_GENERAL)
            sys.exit(EC_ARG_GENERAL)
        # This happens when --help is used, exit gracefully
        sys.exit(0)
    except Exception as e:
        logger.error("Failed to run the program:")
        logger.exception(e)
        sys.exit(1)

    if hasattr(args, "func"):
        # Check for updates only when help is not checked
        update_checker = DockerImageContainerUpdateChecker()
        # Check it in separate thread not to be delayed when there is slow or no internet connection
        update_thread = threading.Thread(target=update_checker.check_for_image_updates)
        update_thread.start()

        # Measure the time it takes to process the input
        start_time: float = time.time()
        current_time: str = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
        logger.info(f"Processing started at: {current_time}")

        # Run subcommand
        try:
            args.func(args)
        except ExpectedException as e:
            logger.error(e.message)
            if e.sdk_error:
                logger.error(e.sdk_error)
            sys.exit(e.error_code)
        except Exception as e:
            # not expected exception -> print stack trace and what exception happened
            logger.error("Failed to run the program:")
            logger.exception(e)
            sys.exit(1)
        finally:
            elapsed_time: float = time.time() - start_time
            current_time = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
            logger.info(f"Processing finished at: {current_time}. Elapsed time: {elapsed_time:.2f} seconds")

            # Make sure to let update thread finish before exiting
            update_thread.join()
    else:
        parser.print_help()


if __name__ == "__main__":
    main()
