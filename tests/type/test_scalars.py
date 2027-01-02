import pickle
from decimal import Decimal
from fractions import Fraction
from math import inf, nan, pi
from typing import Any

from pytest import raises

from graphql.error import GraphQLError
from graphql.language import parse_value as parse_value_to_ast
from graphql.pyutils import Undefined, inspect
from graphql.type import (
    GraphQLInt,
    GraphQLFloat,
    GraphQLString,
    GraphQLBoolean,
    GraphQLID,
    GraphQLScalarType,
    scalars,
)


def describe_type_system_specified_scalar_types():
    def describe_graphql_int():
        def parse_value():
            _parse_value = GraphQLInt.parse_value

            def _parse_value_raises(s: Any, message: str):
                with raises(GraphQLError) as exc_info:
                    _parse_value(s)
                assert str(exc_info.value) == message

            assert _parse_value(1) == 1
            assert _parse_value(0) == 0
            assert _parse_value(-1) == -1

            _parse_value_raises(
                9876504321,
                "Int cannot represent non 32-bit signed integer value: 9876504321",
            )
            _parse_value_raises(
                -9876504321,
                "Int cannot represent non 32-bit signed integer value: -9876504321",
            )
            _parse_value_raises(0.1, "Int cannot represent non-integer value: 0.1")
            _parse_value_raises(nan, "Int cannot represent non-integer value: nan")
            _parse_value_raises(inf, "Int cannot represent non-integer value: inf")
            _parse_value_raises(
                Undefined, "Int cannot represent non-integer value: Undefined"
            )
            _parse_value_raises(None, "Int cannot represent non-integer value: None")
            _parse_value_raises("", "Int cannot represent non-integer value: ''")
            _parse_value_raises("123", "Int cannot represent non-integer value: '123'")
            _parse_value_raises(False, "Int cannot represent non-integer value: False")
            _parse_value_raises(True, "Int cannot represent non-integer value: True")
            _parse_value_raises([1], "Int cannot represent non-integer value: [1]")
            _parse_value_raises(
                {"value": 1}, "Int cannot represent non-integer value: {'value': 1}"
            )

        def parse_literal():
            def _parse_literal(s: str):
                return GraphQLInt.parse_literal(parse_value_to_ast(s))

            def _parse_literal_raises(s: str, message: str):
                with raises(GraphQLError) as exc_info:
                    _parse_literal(s)
                assert str(exc_info.value).startswith(message + "\n")

            assert _parse_literal("1") == 1
            assert _parse_literal("0") == 0
            assert _parse_literal("-1") == -1

            _parse_literal_raises(
                "9876504321",
                "Int cannot represent non 32-bit signed integer value: 9876504321",
            )
            _parse_literal_raises(
                "-9876504321",
                "Int cannot represent non 32-bit signed integer value: -9876504321",
            )
            prefix = "9" * 1000
            for suffix in ("9", "9" * 4000):
                _parse_literal_raises(
                    prefix + suffix,
                    "Int cannot represent non 32-bit signed integer value:"
                    f" {prefix}...",
                )
            assert _parse_literal("2147483647") == 2147483647
            assert _parse_literal("-2147483648") == -2147483648
            _parse_literal_raises(
                "-2147483649",
                "Int cannot represent non 32-bit signed integer value: -2147483649",
            )
            _parse_literal_raises("1.0", "Int cannot represent non-integer value: 1.0")
            _parse_literal_raises(
                "null", "Int cannot represent non-integer value: null"
            )
            _parse_literal_raises(
                "None", "Int cannot represent non-integer value: None"
            )
            _parse_literal_raises('""', 'Int cannot represent non-integer value: ""')
            _parse_literal_raises(
                '"123"', 'Int cannot represent non-integer value: "123"'
            )
            _parse_literal_raises(
                "false", "Int cannot represent non-integer value: false"
            )
            _parse_literal_raises(
                "False", "Int cannot represent non-integer value: False"
            )
            _parse_literal_raises("[1]", "Int cannot represent non-integer value: [1]")
            _parse_literal_raises(
                "{value: 1}", "Int cannot represent non-integer value: {value: 1}"
            )
            _parse_literal_raises(
                "ENUM_VALUE", "Int cannot represent non-integer value: ENUM_VALUE"
            )
            _parse_literal_raises(
                "$var", "Int cannot represent non-integer value: $var"
            )

        def serializes():
            serialize = GraphQLInt.serialize

            assert serialize(1) == 1
            assert serialize("123") == 123
            assert serialize(0) == 0
            assert serialize(-1) == -1
            assert serialize(1e5) == 100000
            assert serialize(False) == 0
            assert serialize(True) == 1
            assert serialize(type("Int", (int,), {})(5)) == 5

            # The GraphQL specification does not allow serializing non-integer
            # values as Int to avoid accidental data loss.
            with raises(GraphQLError) as exc_info:
                serialize(0.1)
            assert str(exc_info.value) == "Int cannot represent non-integer value: 0.1"
            with raises(GraphQLError) as exc_info:
                serialize(1.1)
            assert str(exc_info.value) == "Int cannot represent non-integer value: 1.1"
            with raises(GraphQLError) as exc_info:
                serialize(-1.1)
            assert str(exc_info.value) == "Int cannot represent non-integer value: -1.1"
            with raises(GraphQLError) as exc_info:
                serialize("-1.1")
            assert (
                str(exc_info.value) == "Int cannot represent non-integer value: '-1.1'"
            )
            # Maybe a safe JavaScript int, but bigger than 2^32, so not
            # representable as a GraphQL Int
            with raises(GraphQLError) as exc_info:
                serialize(9876504321)
            assert str(exc_info.value) == (
                "Int cannot represent non 32-bit signed integer value: 9876504321"
            )
            with raises(GraphQLError) as exc_info:
                serialize(-9876504321)
            assert str(exc_info.value) == (
                "Int cannot represent non 32-bit signed integer value: -9876504321"
            )
            # Too big to represent as an Int in JavaScript or GraphQL
            with raises(GraphQLError) as exc_info:
                serialize(1e100)
            assert str(exc_info.value) == (
                "Int cannot represent non 32-bit signed integer value: 1e+100"
            )
            with raises(GraphQLError) as exc_info:
                serialize(-1e100)
            assert str(exc_info.value) == (
                "Int cannot represent non 32-bit signed integer value: -1e+100"
            )
            with raises(GraphQLError) as exc_info:
                serialize("one")
            assert (
                str(exc_info.value) == "Int cannot represent non-integer value: 'one'"
            )
            # Doesn't represent number
            with raises(GraphQLError) as exc_info:
                serialize("")
            assert str(exc_info.value) == "Int cannot represent non-integer value: ''"
            with raises(GraphQLError) as exc_info:
                serialize(nan)
            assert str(exc_info.value) == "Int cannot represent non-integer value: nan"
            with raises(GraphQLError) as exc_info:
                serialize(inf)
            assert str(exc_info.value) == "Int cannot represent non-integer value: inf"
            with raises(GraphQLError) as exc_info:
                serialize([5])
            assert str(exc_info.value) == "Int cannot represent non-integer value: [5]"

        def serializes_other_numeric_types_without_truncation():
            serialize = GraphQLInt.serialize

            result = serialize(Decimal(123))
            assert result == 123
            assert type(result) is int
            assert serialize(Decimal("-1.0")) == -1
            assert serialize(Fraction(4, 2)) == 2

            # Non-integer numbers are not truncated.
            for value in (
                Decimal("2.5"),
                Decimal("-0.9"),
                Decimal("1.0000000000000000000001"),
                Fraction(1, 2),
                Decimal("NaN"),
                Decimal("Infinity"),
            ):
                with raises(GraphQLError) as exc_info:
                    serialize(value)
                assert str(exc_info.value) == (
                    "Int cannot represent non-integer value: " + inspect(value)
                )

            # Objects that are not numbers, but can be converted to an int,
            # are still accepted.
            int_only = type("IntOnly", (), {"__int__": lambda _self: 5})()
            assert serialize(int_only) == 5

        def cannot_be_redefined():
            with raises(TypeError, match="Redefinition of reserved type 'Int'"):
                GraphQLScalarType(name="Int")

        def pickles():
            assert pickle.loads(pickle.dumps(GraphQLInt)) is GraphQLInt

    def describe_graphql_float():
        def parse_value():
            _parse_value = GraphQLFloat.parse_value

            def _parse_value_raises(s: Any, message: str):
                with raises(GraphQLError) as exc_info:
                    _parse_value(s)
                assert str(exc_info.value) == message

            assert _parse_value(1) == 1
            assert _parse_value(0) == 0
            assert _parse_value(-1) == -1
            assert _parse_value(0.1) == 0.1
            assert _parse_value(pi) == pi

            _parse_value_raises(nan, "Float cannot represent non numeric value: nan")
            _parse_value_raises(inf, "Float cannot represent non numeric value: inf")
            _parse_value_raises("", "Float cannot represent non numeric value: ''")
            _parse_value_raises(
                "123", "Float cannot represent non numeric value: '123'"
            )
            _parse_value_raises(
                "123.5", "Float cannot represent non numeric value: '123.5'"
            )
            _parse_value_raises(
                False, "Float cannot represent non numeric value: False"
            )
            _parse_value_raises(True, "Float cannot represent non numeric value: True")
            _parse_value_raises(
                [0.1], "Float cannot represent non numeric value: [0.1]"
            )
            _parse_value_raises(
                {"value": 0.1},
                "Float cannot represent non numeric value: {'value': 0.1}",
            )

        def parse_literal():
            def _parse_literal(s: str):
                return GraphQLFloat.parse_literal(parse_value_to_ast(s))

            def _parse_literal_raises(s: str, message: str):
                with raises(GraphQLError) as exc_info:
                    _parse_literal(s)
                assert str(exc_info.value).startswith(message + "\n")

            assert _parse_literal("1") == 1
            assert _parse_literal("0") == 0
            assert _parse_literal("-1") == -1
            assert _parse_literal("0.1") == 0.1
            assert _parse_literal(str(pi)) == pi

            _parse_literal_raises(
                "null", "Float cannot represent non numeric value: null"
            )
            _parse_literal_raises(
                "None", "Float cannot represent non numeric value: None"
            )
            _parse_literal_raises('""', 'Float cannot represent non numeric value: ""')
            _parse_literal_raises(
                '"123"', 'Float cannot represent non numeric value: "123"'
            )
            _parse_literal_raises(
                '"123.5"', 'Float cannot represent non numeric value: "123.5"'
            )
            _parse_literal_raises(
                "false", "Float cannot represent non numeric value: false"
            )
            _parse_literal_raises(
                "False", "Float cannot represent non numeric value: False"
            )
            _parse_literal_raises(
                "[0.1]", "Float cannot represent non numeric value: [0.1]"
            )
            _parse_literal_raises(
                "{value: 0.1}", "Float cannot represent non numeric value: {value: 0.1}"
            )
            _parse_literal_raises(
                "ENUM_VALUE", "Float cannot represent non numeric value: ENUM_VALUE"
            )
            _parse_literal_raises(
                "$var", "Float cannot represent non numeric value: $var"
            )

        def serializes():
            serialize = GraphQLFloat.serialize

            assert serialize(1) == 1.0
            assert serialize(0) == 0.0
            assert serialize("123.5") == 123.5
            assert serialize(-1) == -1.0
            assert serialize(0.1) == 0.1
            assert serialize(1.1) == 1.1
            assert serialize(-1.1) == -1.1
            assert serialize("-1.1") == -1.1
            assert serialize(False) == 0
            assert serialize(True) == 1
            assert serialize(type("Float", (float,), {})(5.5)) == 5.5

            with raises(GraphQLError) as exc_info:
                serialize(nan)
            assert (
                str(exc_info.value) == "Float cannot represent non numeric value: nan"
            )
            with raises(GraphQLError) as exc_info:
                serialize(inf)
            assert (
                str(exc_info.value) == "Float cannot represent non numeric value: inf"
            )
            with raises(GraphQLError) as exc_info:
                serialize("one")
            assert str(exc_info.value) == (
                "Float cannot represent non numeric value: 'one'"
            )
            with raises(GraphQLError) as exc_info:
                serialize("")
            assert str(exc_info.value) == "Float cannot represent non numeric value: ''"
            with raises(GraphQLError) as exc_info:
                serialize([5])
            assert (
                str(exc_info.value) == "Float cannot represent non numeric value: [5]"
            )

        def cannot_be_redefined():
            with raises(TypeError, match="Redefinition of reserved type 'Float'"):
                GraphQLScalarType(name="Float")

        def pickles():
            assert pickle.loads(pickle.dumps(GraphQLFloat)) is GraphQLFloat

    def describe_graphql_string():
        def parse_value():
            _parse_value = GraphQLString.parse_value

            def _parse_value_raises(s: Any, message: str):
                with raises(GraphQLError) as exc_info:
                    _parse_value(s)
                assert str(exc_info.value) == message

            assert _parse_value("foo") == "foo"

            _parse_value_raises(
                Undefined, "String cannot represent a non string value: Undefined"
            )
            _parse_value_raises(
                None, "String cannot represent a non string value: None"
            )
            _parse_value_raises(1, "String cannot represent a non string value: 1")
            _parse_value_raises(nan, "String cannot represent a non string value: nan")
            _parse_value_raises(
                False, "String cannot represent a non string value: False"
            )
            _parse_value_raises(
                ["foo"], "String cannot represent a non string value: ['foo']"
            )
            _parse_value_raises(
                {"value": "foo"},
                "String cannot represent a non string value: {'value': 'foo'}",
            )

        def parse_literal():
            def _parse_literal(s: str):
                return GraphQLString.parse_literal(parse_value_to_ast(s))

            def _parse_literal_raises(s: str, message: str):
                with raises(GraphQLError) as exc_info:
                    _parse_literal(s)
                assert str(exc_info.value).startswith(message + "\n")

            assert _parse_literal('"foo"') == "foo"
            assert _parse_literal('"""bar"""') == "bar"

            _parse_literal_raises(
                "null", "String cannot represent a non string value: null"
            )
            _parse_literal_raises(
                "None", "String cannot represent a non string value: None"
            )
            _parse_literal_raises("1", "String cannot represent a non string value: 1")
            _parse_literal_raises(
                "0.1", "String cannot represent a non string value: 0.1"
            )
            _parse_literal_raises(
                "false", "String cannot represent a non string value: false"
            )
            _parse_literal_raises(
                "False", "String cannot represent a non string value: False"
            )
            _parse_literal_raises(
                '["foo"]', 'String cannot represent a non string value: ["foo"]'
            )
            _parse_literal_raises(
                '{value: "foo"}',
                'String cannot represent a non string value: {value: "foo"}',
            )
            _parse_literal_raises(
                "ENUM_VALUE", "String cannot represent a non string value: ENUM_VALUE"
            )
            _parse_literal_raises(
                "$var", "String cannot represent a non string value: $var"
            )

        def serializes():
            serialize = GraphQLString.serialize

            assert serialize("string") == "string"
            assert serialize(1) == "1"
            assert serialize(-1.1) == "-1.1"
            assert serialize(True) == "true"
            assert serialize(False) == "false"

            class StringableObjValue:
                def __str__(self):
                    return "something useful"

            assert serialize(StringableObjValue()) == "something useful"

            class StringableUndefinedValue:
                def __str__(self):
                    return "Undefined"

            assert serialize(StringableUndefinedValue()) == "Undefined"

            with raises(GraphQLError) as exc_info:
                serialize(Undefined)
            assert str(exc_info.value) == "String cannot represent value: Undefined"

            with raises(GraphQLError) as exc_info:
                serialize(nan)
            assert str(exc_info.value) == "String cannot represent value: nan"

            with raises(GraphQLError) as exc_info:
                serialize([1])
            assert str(exc_info.value) == "String cannot represent value: [1]"

            with raises(GraphQLError) as exc_info:
                serialize({})
            assert str(exc_info.value) == "String cannot represent value: {}"

            with raises(GraphQLError) as exc_info:
                serialize({"value_of": "value_of string"})
            assert (
                str(exc_info.value) == "String cannot represent value:"
                " {'value_of': 'value_of string'}"
            )

        def cannot_be_redefined():
            with raises(TypeError, match="Redefinition of reserved type 'String'"):
                GraphQLScalarType(name="String")

        def pickles():
            assert pickle.loads(pickle.dumps(GraphQLString)) is GraphQLString

    def describe_graphql_boolean():
        def parse_value():
            _parse_value = GraphQLBoolean.parse_value

            def _parse_value_raises(s: Any, message: str):
                with raises(GraphQLError) as exc_info:
                    _parse_value(s)
                assert str(exc_info.value) == message

            assert _parse_value(True) is True
            assert _parse_value(False) is False

            _parse_value_raises(
                Undefined, "Boolean cannot represent a non boolean value: Undefined"
            )
            _parse_value_raises(
                None, "Boolean cannot represent a non boolean value: None"
            )
            _parse_value_raises(0, "Boolean cannot represent a non boolean value: 0")
            _parse_value_raises(1, "Boolean cannot represent a non boolean value: 1")
            _parse_value_raises(
                nan, "Boolean cannot represent a non boolean value: nan"
            )
            _parse_value_raises("", "Boolean cannot represent a non boolean value: ''")
            _parse_value_raises(
                "false", "Boolean cannot represent a non boolean value: 'false'"
            )
            _parse_value_raises(
                "False", "Boolean cannot represent a non boolean value: 'False'"
            )
            _parse_value_raises(
                [False], "Boolean cannot represent a non boolean value: [False]"
            )
            _parse_value_raises(
                {"value": False},
                "Boolean cannot represent a non boolean value: {'value': False}",
            )

        def parse_literal():
            def _parse_literal(s: str):
                return GraphQLBoolean.parse_literal(parse_value_to_ast(s))

            def _parse_literal_raises(s: str, message: str):
                with raises(GraphQLError) as exc_info:
                    _parse_literal(s)
                assert str(exc_info.value).startswith(message + "\n")

            assert _parse_literal("true") is True
            assert _parse_literal("false") is False

            _parse_literal_raises(
                "True", "Boolean cannot represent a non boolean value: True"
            )
            _parse_literal_raises(
                "False", "Boolean cannot represent a non boolean value: False"
            )
            _parse_literal_raises(
                "null", "Boolean cannot represent a non boolean value: null"
            )
            _parse_literal_raises(
                "None", "Boolean cannot represent a non boolean value: None"
            )
            _parse_literal_raises(
                "0", "Boolean cannot represent a non boolean value: 0"
            )
            _parse_literal_raises(
                "1", "Boolean cannot represent a non boolean value: 1"
            )
            _parse_literal_raises(
                "0.1", "Boolean cannot represent a non boolean value: 0.1"
            )
            _parse_literal_raises(
                '""', 'Boolean cannot represent a non boolean value: ""'
            )
            _parse_literal_raises(
                '"false"', 'Boolean cannot represent a non boolean value: "false"'
            )
            _parse_literal_raises(
                '"False"', 'Boolean cannot represent a non boolean value: "False"'
            )
            _parse_literal_raises(
                "[false]", "Boolean cannot represent a non boolean value: [false]"
            )
            _parse_literal_raises(
                "[False]", "Boolean cannot represent a non boolean value: [False]"
            )
            _parse_literal_raises(
                "{value: false}",
                "Boolean cannot represent a non boolean value: {value: false}",
            )
            _parse_literal_raises(
                "{value: False}",
                "Boolean cannot represent a non boolean value: {value: False}",
            )
            _parse_literal_raises(
                "ENUM_VALUE", "Boolean cannot represent a non boolean value: ENUM_VALUE"
            )
            _parse_literal_raises(
                "$var", "Boolean cannot represent a non boolean value: $var"
            )

        def serializes():
            serialize = GraphQLBoolean.serialize

            assert serialize(1) is True
            assert serialize(0) is False
            assert serialize(True) is True
            assert serialize(False) is False
            with raises(TypeError, match="not an acceptable base type"):
                # you can't subclass bool in Python
                assert serialize(type("Boolean", (bool,), {})(True)) is True

            with raises(GraphQLError) as exc_info:
                serialize(nan)
            assert str(exc_info.value) == (
                "Boolean cannot represent a non boolean value: nan"
            )

            with raises(GraphQLError) as exc_info:
                serialize("")
            assert str(exc_info.value) == (
                "Boolean cannot represent a non boolean value: ''"
            )

            with raises(GraphQLError) as exc_info:
                serialize("True")
            assert str(exc_info.value) == (
                "Boolean cannot represent a non boolean value: 'True'"
            )

            with raises(GraphQLError) as exc_info:
                serialize([False])
            assert str(exc_info.value) == (
                "Boolean cannot represent a non boolean value: [False]"
            )

            with raises(GraphQLError) as exc_info:
                serialize({})
            assert str(exc_info.value) == (
                "Boolean cannot represent a non boolean value: {}"
            )

        def cannot_be_redefined():
            with raises(TypeError, match="Redefinition of reserved type 'Boolean'"):
                GraphQLScalarType(name="Boolean")

        def pickles():
            assert pickle.loads(pickle.dumps(GraphQLBoolean)) is GraphQLBoolean

    def describe_graphql_id():
        def rejects_integers_with_too_many_digits_for_a_string_conversion(monkeypatch):
            class LimitedStr(str):
                def __new__(cls, _value: Any):
                    raise ValueError("Exceeds the limit for string conversion")

            # The limit does not exist in old Python versions and can be changed.
            monkeypatch.setattr(scalars, "str", LimitedStr, raising=False)
            for convert in GraphQLID.parse_value, GraphQLID.serialize:
                with raises(GraphQLError) as exc_info:
                    convert(10**5000)
                assert exc_info.value.message == (
                    "ID cannot represent value: <very large int>"
                )

        def parse_value():
            _parse_value = GraphQLID.parse_value

            def _parse_value_raises(s: Any, message: str):
                with raises(GraphQLError) as exc_info:
                    _parse_value(s)
                assert str(exc_info.value) == message

            assert _parse_value("") == ""
            assert _parse_value("1") == "1"
            assert _parse_value("foo") == "foo"
            assert _parse_value(1) == "1"
            assert _parse_value(0) == "0"
            assert _parse_value(-1) == "-1"
            assert _parse_value(1.0) == "1"

            # Maximum and minimum safe numbers in JS
            assert _parse_value(9007199254740991) == "9007199254740991"
            assert _parse_value(-9007199254740991) == "-9007199254740991"

            _parse_value_raises(Undefined, "ID cannot represent value: Undefined")
            _parse_value_raises(None, "ID cannot represent value: None")
            _parse_value_raises(0.1, "ID cannot represent value: 0.1")
            _parse_value_raises(nan, "ID cannot represent value: nan")
            _parse_value_raises(inf, "ID cannot represent value: inf")
            _parse_value_raises(False, "ID cannot represent value: False")
            _parse_value_raises(["1"], "ID cannot represent value: ['1']")
            _parse_value_raises(
                {"value": "1"}, "ID cannot represent value: {'value': '1'}"
            )

        def parse_literal():
            def _parse_literal(s: str):
                return GraphQLID.parse_literal(parse_value_to_ast(s))

            def _parse_literal_raises(s: str, message: str):
                with raises(GraphQLError) as exc_info:
                    _parse_literal(s)
                assert str(exc_info.value).startswith(message + "\n")

            assert _parse_literal('""') == ""
            assert _parse_literal('"1"') == "1"
            assert _parse_literal('"foo"') == "foo"
            assert _parse_literal('"""foo"""') == "foo"
            assert _parse_literal("1") == "1"
            assert _parse_literal("0") == "0"
            assert _parse_literal("-1") == "-1"

            # Support arbitrary long numbers even if they can't be represented in JS
            assert _parse_literal("90071992547409910") == "90071992547409910"
            assert _parse_literal("-90071992547409910") == "-90071992547409910"

            _parse_literal_raises(
                "null", "ID cannot represent a non-string and non-integer value: null"
            )
            _parse_literal_raises(
                "None", "ID cannot represent a non-string and non-integer value: None"
            )
            _parse_literal_raises(
                "0.1", "ID cannot represent a non-string and non-integer value: 0.1"
            )
            _parse_literal_raises(
                "false", "ID cannot represent a non-string and non-integer value: false"
            )
            _parse_literal_raises(
                "False", "ID cannot represent a non-string and non-integer value: False"
            )
            _parse_literal_raises(
                '["1"]', 'ID cannot represent a non-string and non-integer value: ["1"]'
            )
            _parse_literal_raises(
                '{value: "1"}',
                "ID cannot represent a non-string and non-integer value:"
                ' {value: "1"}',
            )
            _parse_literal_raises(
                "ENUM_VALUE",
                "ID cannot represent a non-string and non-integer value: ENUM_VALUE",
            )
            _parse_literal_raises(
                "$var", "ID cannot represent a non-string and non-integer value: $var"
            )

        def serializes():
            serialize = GraphQLID.serialize

            assert serialize("string") == "string"
            assert serialize("false") == "false"
            assert serialize("") == ""
            assert serialize(123) == "123"
            assert serialize(42.0) == "42"
            assert serialize(0) == "0"
            assert serialize(-1) == "-1"

            class ObjValue:
                def __init__(self, value):
                    self._id = value

                def __str__(self):
                    return str(self._id)

            obj_value = ObjValue(123)
            assert serialize(obj_value) == "123"
            assert serialize(ObjValue("Undefined")) == "Undefined"

            with raises(GraphQLError) as exc_info:
                serialize(Undefined)
            assert str(exc_info.value) == "ID cannot represent value: Undefined"

            with raises(GraphQLError) as exc_info:
                serialize(True)
            assert str(exc_info.value) == "ID cannot represent value: True"

            with raises(GraphQLError) as exc_info:
                serialize(3.14)
            assert str(exc_info.value) == "ID cannot represent value: 3.14"

            with raises(GraphQLError) as exc_info:
                serialize({})
            assert str(exc_info.value) == "ID cannot represent value: {}"

            with raises(GraphQLError) as exc_info:
                serialize(["abc"])
            assert str(exc_info.value) == "ID cannot represent value: ['abc']"

        def cannot_be_redefined():
            with raises(TypeError, match="Redefinition of reserved type 'ID'"):
                GraphQLScalarType(name="ID")

        def pickles():
            assert pickle.loads(pickle.dumps(GraphQLID)) is GraphQLID
