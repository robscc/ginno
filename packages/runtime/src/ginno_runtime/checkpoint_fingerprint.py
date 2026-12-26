"""Private in-memory accelerators for JsonPlus message comparisons."""

from sys import getsizeof

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage


def plain(message) -> bool:
    """Only the built-in flat shapes whose entire model_dump is their fields.

    Check both operands before dict equality. Equality alone can conflate
    bool/int, ignore map ordering or execute user-defined equality. No nested
    values, extras, subclasses, model_copy overrides or custom encoders here.
    """
    kind = type(message)
    if (
        kind is not ToolMessage
        and kind is not HumanMessage
        and kind is not AIMessage
        and kind is not SystemMessage
    ):
        return False
    d = message.__dict__
    try:
        if (
            message.__pydantic_extra__
            or type(d["content"]) is not str
            or type(d["id"]) is not str
            or type(d["type"]) is not str
            or (d["name"] is not None and type(d["name"]) is not str)
            or type(d["additional_kwargs"]) is not dict
            or d["additional_kwargs"]
            or type(d["response_metadata"]) is not dict
            or d["response_metadata"]
        ):
            return False
        if kind is ToolMessage:
            return (
                len(d) == 9
                and type(d["tool_call_id"]) is str
                and type(d["status"]) is str
                and d["artifact"] is None
            )
        if kind is AIMessage:
            return (
                len(d) == 9
                and type(d["tool_calls"]) is list
                and not d["tool_calls"]
                and type(d["invalid_tool_calls"]) is list
                and not d["invalid_tool_calls"]
                and d["usage_metadata"] is None
            )
        return len(d) == 6
    except KeyError:
        return False


class Fingerprints(list):
    """Only committed, decoded messages enter this cache. Charge shared bytes
    again for each retained version so eviction never undercounts references.
    """

    __slots__ = ("flat", "payload_size")

    def __init__(self, messages, dumps, prefix=None):
        super().__init__(prefix if prefix is not None else ())
        tail = messages[len(self) :]
        self.flat = (prefix.flat if prefix is not None else b"") + bytes(map(plain, tail))
        self.payload_size = prefix.payload_size if prefix is not None else 0
        for message in tail:
            tag, data = dumps(message)
            item = (tag, bytes(data) if isinstance(data, bytearray) else data)
            self.append(item)
            self.payload_size += getsizeof(item) + getsizeof(item[1]) + getsizeof(tag)

    @property
    def size(self):
        return getsizeof(self) + getsizeof(self.flat) + self.payload_size
