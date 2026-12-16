import copy
import re
from typing import Any, ClassVar, TextIO

from pydantic import ValidationError

from sgf_parser import models
from sgf_parser.models import ParseState
from sgf_parser.models.method import Method, MethodData

# Fields are generally separated by "," and contain a single "="
# separating the key from the value. However, some fields have values
# containing ",", with no quoting. To handle this, we require the key
# to contain only a-z and A-Z. In addition, the Geotech AB extension,
# have date fields (key "%") with no "=" separating the key from the
# value...
_RE_FIELD_SEP = re.compile(r",(?=[a-zA-Z%])")


class Parser:
    """
    A class to parse an SGF file
    """

    method_code_class_mapping: ClassVar[dict[str, type[Method]]] = {
        "2": models.MethodWST,
        "07": models.MethodCPT,
        "10": models.MethodSLB,
        "101": models.MethodWST,
        "102": models.MethodWST,
        "107A": models.MethodCPT,
        "107B": models.MethodCPT,
        "108A": models.MethodDP,
        "108B": models.MethodDP,
        "108C": models.MethodDP,
        "108D": models.MethodDP,
        "108E": models.MethodDP,
        "11": models.MethodSTI,
        "12": models.MethodSRS,
        "13": models.MethodSVT,
        "23": models.MethodRP,
        "24": models.MethodTOT,
        "3": models.MethodTR,
        "35": models.MethodDT,
        "41": models.MethodSRS,
        "42": models.MethodSRS,
        "7": models.MethodCPT,
        "71": models.MethodSRS,
        "72": models.MethodSRS,
        "73": models.MethodSRS,
        "8": models.MethodDP,
        "9": models.MethodDP,
    }

    def parse(self, file: TextIO) -> list[Method]:
        """
        Parse the SGF file

        The file parameter must be an opened file in text mode (with correct character encoding), pointing at the start
        of the file to parse. The file pointer may not point at the end of the file when this method returns.
        Active states are reset when parsing finishes.
        """

        blocks = {
            "£": ParseState.METHOD,
            "$": ParseState.HEADER,
            "#": ParseState.DATA,
            "€": ParseState.METHOD,
            "#$": ParseState.QUIT,
        }
        methods: list[Method] = []
        method: Method | None = None
        header: dict[str, Any] = {}
        header_lines: dict[str, int] = {}

        state = None
        for line_number, row in enumerate(file, start=1):
            row = row.rstrip()
            if not row:
                continue

            # Possible state changes
            if row in blocks:
                _new_state = blocks[row]
                _old_state = state
                if _new_state == ParseState.DATA and state in (ParseState.HEADER, ParseState.METHOD):
                    # Starting a new data block, so store the current collected header in a new method
                    method = self.parse_header(header, header_lines)
                    header = {}
                    header_lines = {}
                elif _new_state == ParseState.DATA and _old_state == ParseState.DATA:
                    # Starting a new data block, while handling data. No new header,
                    # so use the previous method to create a new method of the same type
                    if not method:
                        raise ValueError("Data block found without a preceding header")
                    methods.append(method)
                    method = copy.copy(method)
                    method.method_data = []
                elif _new_state in (ParseState.HEADER, ParseState.METHOD) and _old_state == ParseState.DATA:
                    # Finished populating current method, since new method is starting
                    # Store the current method, and empty the current method
                    if method:
                        methods.append(method)
                    else:
                        raise ValueError("Header block found after a data block that had no header")
                    method = None
                state = _new_state
                continue

            match state:
                case ParseState.HEADER | ParseState.METHOD:
                    row_dict = self._convert_str_to_dict(row)
                    header |= row_dict
                    header_lines |= dict.fromkeys(row_dict, line_number)
                case ParseState.DATA:
                    if not method:
                        raise ValueError("No method to add data to")
                    method.method_data.append(self.parse_data(method, row, line_number))
                case ParseState.QUIT:
                    break
                case None:
                    raise ValueError("First block is not a main block")

        if method:
            method.post_processing()
            methods.append(method)

        for parsed_method in methods:
            parsed_method.reset_active_states()

        return methods

    @staticmethod
    def _convert_str_to_dict(line: str) -> dict[str, Any]:
        """
        Convert row to dict. If repeated keys, then append values with ", " (comma and a space) as a separator
        """
        line = line.rstrip(",")
        result: dict[str, Any] = {}
        for k, v in (i.split("=", 1) if "=" in i else [i[0], i[1:]] for i in re.split(_RE_FIELD_SEP, line) if i):
            if not v or not v.strip():
                # Empty or whitespace-only values are treated as missing
                continue
            if k in result:
                result[k] += f", {v}"
            else:
                result[k] = v
        return result

    @staticmethod
    def _format_validation_error(exc: ValidationError, line_numbers: dict[str, int] | int | None) -> str:
        """
        Describe each invalid field with its value, and the line number it was found on
        """
        messages = []
        for error in exc.errors():
            field = ".".join(str(part) for part in error["loc"])
            if isinstance(line_numbers, int):
                line = line_numbers
            elif line_numbers:
                line = line_numbers.get(str(error["loc"][0])) if error["loc"] else None
            else:
                line = None
            where = f" on line {line}" if line is not None else ""
            messages.append(f"Invalid value {error.get('input')!r} for field {field!r}{where}: {error['msg']}")
        return "; ".join(messages)

    def parse_header(self, header: dict[str, Any], line_numbers: dict[str, int] | None = None) -> Method:
        """
        When finished collecting the header dict, then create the Method object

        Raises ValueError (with field name, value and line number when known) if a header value is invalid.
        """
        if "HM" not in header:
            raise ValueError("Header does not contain a HM field")

        if header["HM"] not in self.method_code_class_mapping:
            raise ValueError(f"Unsupported value in the HM field {header['HM']!r}")

        try:
            return self.method_code_class_mapping[header["HM"]].model_validate(header)
        except ValidationError as exc:
            raise ValueError(self._format_validation_error(exc, line_numbers)) from exc

    def parse_data(self, method: Method, row: str, line_number: int | None = None) -> MethodData:
        """
        Parse a data row. Raises ValueError (with field name, value and line number) if a value is invalid.
        """
        row_dict = self._convert_str_to_dict(row)
        try:
            method_data = method.method_data_type.model_validate(row_dict)
        except ValidationError as exc:
            raise ValueError(self._format_validation_error(exc, line_number)) from exc
        if hasattr(method_data, "flushing"):
            method_data.flushing = method.is_flushing_active(method_data)
        if hasattr(method_data, "hammering"):
            method_data.hammering = method.is_hammer_active(method_data)
        if hasattr(method_data, "increased_rotation_rate"):
            method_data.increased_rotation_rate = method.is_increased_rotation_active(method_data)
        return method_data
