from __future__ import annotations

from asyncio import Event, Future, ensure_future, sleep
from typing import TYPE_CHECKING, Any, NamedTuple, cast

import pytest

from graphql.error import GraphQLError
from graphql.execution import (
    AbortedGraphQLExecutionError,
    CompletedResult,
    ExecutionResult,
    ExperimentalIncrementalExecutionResults,
    IncrementalDeferResult,
    IncrementalResult,
    InitialIncrementalExecutionResult,
    PendingResult,
    SubsequentIncrementalExecutionResult,
    execute,
    experimental_execute_incrementally,
)
from graphql.execution.incremental import DeliveryGroup
from graphql.language import DocumentNode, parse
from graphql.pyutils import AbortController, AbortError, Path, is_awaitable
from graphql.type import (
    GraphQLField,
    GraphQLID,
    GraphQLList,
    GraphQLNonNull,
    GraphQLObjectType,
    GraphQLSchema,
    GraphQLString,
)
from graphql.utilities import build_schema

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

pytestmark = pytest.mark.anyio

friend_type = GraphQLObjectType(
    "Friend",
    {
        "id": GraphQLField(GraphQLID),
        "name": GraphQLField(GraphQLString),
        "nonNullName": GraphQLField(GraphQLNonNull(GraphQLString)),
    },
)


class Friend(NamedTuple):
    id: int
    name: str


friends = [Friend(2, "Han"), Friend(3, "Leia"), Friend(4, "C-3PO")]

deeper_object = GraphQLObjectType(
    "DeeperObject",
    {
        "foo": GraphQLField(GraphQLString),
        "bar": GraphQLField(GraphQLString),
        "baz": GraphQLField(GraphQLString),
        "bak": GraphQLField(GraphQLString),
    },
)

nested_object = GraphQLObjectType(
    "NestedObject",
    {"deeperObject": GraphQLField(deeper_object), "name": GraphQLField(GraphQLString)},
)

another_nested_object = GraphQLObjectType(
    "AnotherNestedObject", {"deeperObject": GraphQLField(deeper_object)}
)

hero = {
    "name": "Luke",
    "id": 1,
    "friends": friends,
    "nestedObject": nested_object,
    "AnotherNestedObject": another_nested_object,
}

c = GraphQLObjectType(
    "c",
    {
        "d": GraphQLField(GraphQLString),
        "nonNullErrorField": GraphQLField(GraphQLNonNull(GraphQLString)),
    },
)

e = GraphQLObjectType(
    "e",
    {
        "f": GraphQLField(GraphQLString),
    },
)

b = GraphQLObjectType(
    "b",
    {
        "c": GraphQLField(c),
        "e": GraphQLField(e),
    },
)

a = GraphQLObjectType(
    "a",
    {
        "b": GraphQLField(b),
        "someField": GraphQLField(GraphQLString),
        "nonNullErrorField": GraphQLField(GraphQLNonNull(GraphQLString)),
    },
)

g = GraphQLObjectType(
    "g",
    {
        "h": GraphQLField(GraphQLString),
    },
)

hero_type = GraphQLObjectType(
    "Hero",
    {
        "id": GraphQLField(GraphQLID),
        "name": GraphQLField(GraphQLString),
        "nonNullName": GraphQLField(GraphQLNonNull(GraphQLString)),
        "friends": GraphQLField(GraphQLList(friend_type)),
        "nestedObject": GraphQLField(nested_object),
        "anotherNestedObject": GraphQLField(another_nested_object),
    },
)

query = GraphQLObjectType(
    "Query",
    {"hero": GraphQLField(hero_type), "a": GraphQLField(a), "g": GraphQLField(g)},
)

schema = GraphQLSchema(query)

user_type = GraphQLObjectType("User", {"id": GraphQLField(GraphQLID)})

todo_type = GraphQLObjectType(
    "Todo",
    {
        "id": GraphQLField(GraphQLID),
        "items": GraphQLField(GraphQLList(GraphQLString)),
        "author": GraphQLField(user_type),
    },
)

cancellation_schema = GraphQLSchema(
    GraphQLObjectType(
        "Query",
        {
            "todo": GraphQLField(todo_type),
            "blocker": GraphQLField(GraphQLString),
            "scalarList": GraphQLField(GraphQLList(GraphQLString)),
            "slowScalarList": GraphQLField(GraphQLList(GraphQLString)),
        },
    )
)


class Resolvers:
    """Various resolver functions for testing"""

    @staticmethod
    def null(_info) -> None:
        """A resolver returning a null value synchronously"""
        return

    @staticmethod
    async def null_async(_info) -> None:
        """A resolver returning a null value asynchronously"""
        return

    @staticmethod
    async def slow(_info) -> str:
        """Simulate a slow async resolver returning a non-null value"""
        await sleep(0)
        return "slow"

    @staticmethod
    async def slow_null(_info) -> None:
        """Simulate a slow async resolver returning a null value"""
        await sleep(0)

    @staticmethod
    def bad(_info) -> str:
        """Simulate a bad resolver raising an error"""
        raise RuntimeError("bad")

    @staticmethod
    async def first_friend(_info) -> AsyncGenerator[Friend, None]:
        """An async generator yielding the first friend"""
        yield friends[0]


async def complete(
    document: DocumentNode, root_value: Any = None, enable_early_execution: bool = False
) -> Any:
    result = experimental_execute_incrementally(
        schema,
        document,
        root_value or {"hero": hero},
        enable_early_execution=enable_early_execution,
    )
    if is_awaitable(result):
        result = await result

    if isinstance(result, ExperimentalIncrementalExecutionResults):
        return [result.initial_result.formatted] + [
            patch.formatted async for patch in result.subsequent_results
        ]

    assert isinstance(result, ExecutionResult)
    return result.formatted


def modified_args(args: dict[str, Any], **modifications: Any) -> dict[str, Any]:
    return args | modifications


def describe_execute_defer_directive():
    """Execute: Defer Directive"""

    async def delivers_new_defers_inline_above_the_group_limit():
        """Delivers new defers inline above the limit and keeps defers on list items"""
        group = "... @defer(if: $deferHere) { id } "

        def get_document(defer_here: bool) -> DocumentNode:
            return parse(
                f"""
                query ($deferHere: Boolean! = {str(defer_here).lower()}) {{
                  ... @defer(label: "outer") {{
                    hero {{
                      {group * 100}
                      ... @defer(label: "overflow", if: $deferHere) {{
                        id
                        ... @defer(label: "nested", if: $deferHere) {{ inner: id }}
                        friends @stream(initialCount: 1) {{
                          id
                          ... @defer(label: "inside") {{ name }}
                        }}
                      }}
                      ... @defer(label: "other", if: $deferHere) {{ other: id }}
                    }}
                  }}
                }}
                """
            )

        result = await complete(get_document(True))
        assert result == await complete(get_document(False))
        labels = {
            pending.get("label")
            for part in result
            for pending in part.get("pending", ())
        }
        assert {"outer", "inside"} <= labels
        assert "other" not in labels

    async def keeps_the_outer_defer_when_a_fragment_exceeds_its_visit_limit():
        document = parse(
            f"""
            {{
              hero {{ id }}
              ... @defer(label: "outer") {{
                hero {{ ...Details }}
              }}
            }}
            fragment Details on Hero {{
              {"...Name @defer " * 101}
            }}
            fragment Name on Hero {{ name }}
            """
        )
        assert await complete(document) == [
            {
                "data": {"hero": {"id": "1"}},
                "pending": [{"id": "0", "path": [], "label": "outer"}],
                "hasNext": True,
            },
            {
                "incremental": [
                    {"id": "0", "data": {"name": "Luke"}, "subPath": ["hero"]}
                ],
                "completed": [{"id": "0"}],
                "hasNext": False,
            },
        ]

    async def counts_each_defer_once_per_field_and_preserves_disjoint_defers():
        groups = [
            f'... @defer(label: "group{i}")'
            f" {{ alias{i}: id {'name name' if i < 100 else ''} }}"
            for i in range(101)
        ]
        result = await complete(parse(f"{{ hero {{ {' '.join(groups)} }} }}"))
        assert result[0] == {
            "data": {"hero": {}},
            "pending": [
                {"id": str(i), "path": ["hero"], "label": f"group{i}"}
                for i in range(101)
            ],
            "hasNext": True,
        }

    async def recognizes_a_later_ancestor_and_retains_a_shallower_unrelated_defer():
        document = parse(
            """
            {
              hero {
                ... @defer {
                  ... @defer(label: "outer") {
                    ... @defer {
                      ... @defer { name }
                    }
                    name
                  }
                }
                ... @defer(label: "sibling") { name }
              }
            }
            """
        )
        assert await complete(document) == [
            {
                "data": {"hero": {}},
                "pending": [
                    {"id": "0", "path": ["hero"], "label": "outer"},
                    {"id": "1", "path": ["hero"], "label": "sibling"},
                ],
                "hasNext": True,
            },
            {
                "incremental": [{"id": "0", "data": {"name": "Luke"}}],
                "completed": [{"id": "0"}, {"id": "1"}],
                "hasNext": False,
            },
        ]

    async def executes_deferred_groups_early_after_a_synchronous_initial_result():
        started = Event()

        def name(_info):
            started.set()
            return "Luke"

        result = experimental_execute_incrementally(
            schema,
            parse("{ hero { id ... @defer { name } } }"),
            {"hero": {"id": 1, "name": name}},
            enable_early_execution=True,
        )
        assert isinstance(result, ExperimentalIncrementalExecutionResults)
        assert not started.is_set()
        await sleep(0)
        assert started.is_set()
        await result.subsequent_results.aclose()

    def can_format_and_print_pending_result():
        """Can format and print a PendingResult"""
        result = PendingResult("foo", [])
        assert result.formatted == {"id": "foo", "path": []}
        assert str(result) == "PendingResult(id='foo', path=[])"

        result = PendingResult(id="foo", path=["bar", 1], label="baz")
        assert result.formatted == {"id": "foo", "path": ["bar", 1], "label": "baz"}
        assert str(result) == "PendingResult(id='foo', path=['bar', 1], label='baz')"

    def can_compare_pending_result():
        """Can compare a PendingResult"""
        args: dict[str, Any] = {"id": "foo", "path": ["bar", 1], "label": "baz"}
        result = PendingResult(**args)
        assert result == PendingResult(**args)
        assert result != PendingResult(**modified_args(args, id="bar"))
        assert result != PendingResult(**modified_args(args, path=["bar", 2]))
        assert result != PendingResult(**modified_args(args, label="bar"))
        assert result == tuple(args.values())
        assert result == tuple(args.values())[:2]
        assert result != tuple(args.values())[:1]
        assert result != (*tuple(args.values())[:1], ["bar", 2])
        assert result == args
        assert result != {**args, "id": "bar"}
        assert result != {**args, "path": ["bar", 2]}
        assert result != {**args, "label": "bar"}

    def can_format_and_print_completed_result():
        """Can format and print a CompletedResult"""
        result = CompletedResult("foo")
        assert result.formatted == {"id": "foo"}
        assert str(result) == "CompletedResult(id='foo')"

        result = CompletedResult(id="foo", errors=[GraphQLError("oops")])
        assert result.formatted == {"id": "foo", "errors": [{"message": "oops"}]}
        assert str(result) == "CompletedResult(id='foo', errors=[GraphQLError('oops')])"

    def can_compare_completed_result():
        """Can compare a CompletedResult"""
        args: dict[str, Any] = {"id": "foo", "errors": []}
        result = CompletedResult(**args)
        assert result == CompletedResult(**args)
        assert result != CompletedResult(**modified_args(args, id="bar"))
        assert result != CompletedResult(
            **modified_args(args, errors=[GraphQLError("oops")])
        )
        assert result == tuple(args.values())
        assert result != tuple(args.values())[:1]
        assert result != (*tuple(args.values())[:1], [GraphQLError("oops")])
        assert result == args
        assert result != {**args, "id": "bar"}
        assert result != {**args, "errors": [{"message": "oops"}]}

    def can_format_and_print_incremental_defer_result():
        """Can format and print an IncrementalDeferResult"""
        result = IncrementalDeferResult(data={}, id="foo")
        assert result.formatted == {"data": {}, "id": "foo"}
        assert str(result) == "IncrementalDeferResult(data={}, id='foo')"

        result = IncrementalDeferResult(
            data={"hello": "world"},
            id="foo",
            sub_path=["bar", 1],
            errors=[GraphQLError("oops")],
            extensions={"baz": 2},
        )
        assert result.formatted == {
            "data": {"hello": "world"},
            "id": "foo",
            "subPath": ["bar", 1],
            "errors": [{"message": "oops"}],
            "extensions": {"baz": 2},
        }
        assert (
            str(result) == "IncrementalDeferResult(data={'hello': 'world'},"
            " id='foo', sub_path=['bar', 1], errors=[GraphQLError('oops')],"
            " extensions={'baz': 2})"
        )

    def can_compare_incremental_defer_result():
        """Can compare an IncrementalDeferResult"""
        args: dict[str, Any] = {
            "data": {"hello": "world"},
            "id": "foo",
            "sub_path": ["bar", 1],
            "errors": [GraphQLError("oops")],
            "extensions": {"baz": 2},
        }
        result = IncrementalDeferResult(**args)
        assert result == IncrementalDeferResult(**args)
        assert result != IncrementalDeferResult(
            **modified_args(args, data={"hello": "foo"})
        )
        assert result != IncrementalDeferResult(**modified_args(args, id="bar"))
        assert result != IncrementalDeferResult(
            **modified_args(args, sub_path=["bar", 2])
        )
        assert result != IncrementalDeferResult(**modified_args(args, errors=[]))
        assert result != IncrementalDeferResult(
            **modified_args(args, extensions={"baz": 1})
        )
        assert result == tuple(args.values())
        assert result == tuple(args.values())[:4]
        assert result == tuple(args.values())[:3]
        assert result == tuple(args.values())[:2]
        assert result != tuple(args.values())[:1]
        assert result != ({"hello": "world"}, "bar")
        args["subPath"] = args.pop("sub_path")
        assert result == args
        assert result != {**args, "data": {"hello": "foo"}}
        assert result != {**args, "id": "bar"}
        assert result != {**args, "subPath": ["bar", 2]}
        assert result != {**args, "errors": []}
        assert result != {**args, "extensions": {"baz": 1}}

    def can_format_and_print_initial_incremental_execution_result():
        """Can format and print an InitialIncrementalExecutionResult"""
        result = InitialIncrementalExecutionResult()
        assert result.formatted == {"data": None, "hasNext": False, "pending": []}
        assert str(result) == "InitialIncrementalExecutionResult(data=None)"

        result = InitialIncrementalExecutionResult(has_next=True)
        assert result.formatted == {"data": None, "hasNext": True, "pending": []}
        assert str(result) == "InitialIncrementalExecutionResult(data=None, has_next)"

        result = InitialIncrementalExecutionResult(
            data={"hello": "world"},
            errors=[GraphQLError("msg")],
            pending=[PendingResult("foo", ["bar"])],
            has_next=True,
            extensions={"baz": 2},
        )
        assert result.formatted == {
            "data": {"hello": "world"},
            "errors": [{"message": "msg"}],
            "pending": [{"id": "foo", "path": ["bar"]}],
            "hasNext": True,
            "extensions": {"baz": 2},
        }
        assert (
            str(result) == "InitialIncrementalExecutionResult("
            "data={'hello': 'world'}, errors=[GraphQLError('msg')],"
            " pending=[PendingResult(id='foo', path=['bar'])], has_next,"
            " extensions={'baz': 2})"
        )

    def can_compare_initial_incremental_execution_result():
        """Can compare an InitialIncrementalExecutionResult"""
        args: dict[str, Any] = {
            "data": {"hello": "world"},
            "errors": [GraphQLError("msg")],
            "pending": [PendingResult("foo", ["bar"])],
            "has_next": True,
            "extensions": {"baz": 2},
        }
        result = InitialIncrementalExecutionResult(**args)
        assert result == InitialIncrementalExecutionResult(**args)
        assert result != InitialIncrementalExecutionResult(
            **modified_args(args, data={"hello": "foo"})
        )
        assert result != InitialIncrementalExecutionResult(
            **modified_args(args, errors=[])
        )
        assert result != InitialIncrementalExecutionResult(
            **modified_args(args, pending=[])
        )
        assert result != InitialIncrementalExecutionResult(
            **modified_args(args, has_next=False)
        )
        assert result != InitialIncrementalExecutionResult(
            **modified_args(args, extensions={"baz": 1})
        )
        assert result == tuple(args.values())
        assert result == tuple(args.values())[:5]
        assert result == tuple(args.values())[:4]
        assert result == tuple(args.values())[:3]
        assert result == tuple(args.values())[:2]
        assert result != tuple(args.values())[:1]
        assert result != ({"hello": "foo"}, [])

        assert result == {
            "data": {"hello": "world"},
            "errors": [GraphQLError("msg")],
            "pending": [PendingResult("foo", ["bar"])],
            "hasNext": True,
            "extensions": {"baz": 2},
        }
        assert result != {
            "errors": [GraphQLError("msg")],
            "pending": [PendingResult("foo", ["bar"])],
            "hasNext": True,
            "extensions": {"baz": 2},
        }
        assert result != {
            "data": {"hello": "world"},
            "pending": [PendingResult("foo", ["bar"])],
            "hasNext": True,
            "extensions": {"baz": 2},
        }
        assert result != {
            "data": {"hello": "world"},
            "errors": [GraphQLError("msg")],
            "hasNext": True,
            "extensions": {"baz": 2},
        }
        assert result != {
            "data": {"hello": "world"},
            "errors": [GraphQLError("msg")],
            "pending": [PendingResult("foo", ["bar"])],
            "extensions": {"baz": 2},
        }
        assert result != {
            "data": {"hello": "world"},
            "errors": [GraphQLError("msg")],
            "pending": [PendingResult("foo", ["bar"])],
            "hasNext": True,
        }

    def can_format_and_print_subsequent_incremental_execution_result():
        """Can format and print a SubsequentIncrementalExecutionResult"""
        result = SubsequentIncrementalExecutionResult()
        assert result.formatted == {"hasNext": False}
        assert str(result) == "SubsequentIncrementalExecutionResult()"

        result = SubsequentIncrementalExecutionResult(has_next=True)
        assert result.formatted == {"hasNext": True}
        assert str(result) == "SubsequentIncrementalExecutionResult(has_next)"

        pending = [PendingResult("foo", ["bar"])]
        incremental = [
            cast("IncrementalResult", IncrementalDeferResult({"foo": 1}, "bar"))
        ]
        completed = [CompletedResult("foo")]
        result = SubsequentIncrementalExecutionResult(
            has_next=True,
            pending=pending,
            incremental=incremental,
            completed=completed,
            extensions={"baz": 2},
        )
        assert result.formatted == {
            "hasNext": True,
            "pending": [{"id": "foo", "path": ["bar"]}],
            "incremental": [{"data": {"foo": 1}, "id": "bar"}],
            "completed": [{"id": "foo"}],
            "extensions": {"baz": 2},
        }
        assert (
            str(result) == "SubsequentIncrementalExecutionResult(has_next,"
            " pending[1], incremental[1], completed[1], extensions={'baz': 2})"
        )

    def can_compare_subsequent_incremental_execution_result():
        """Can compare a SubsequentIncrementalExecutionResult"""
        pending = [PendingResult("foo", ["bar"])]
        incremental = [
            cast("IncrementalResult", IncrementalDeferResult({"foo": 1}, "bar"))
        ]
        completed = [CompletedResult("foo")]
        args: dict[str, Any] = {
            "has_next": True,
            "pending": pending,
            "incremental": incremental,
            "completed": completed,
            "extensions": {"baz": 2},
        }
        result = SubsequentIncrementalExecutionResult(**args)
        assert result == SubsequentIncrementalExecutionResult(**args)
        assert result != SubsequentIncrementalExecutionResult(
            **modified_args(args, pending=[])
        )
        assert result != SubsequentIncrementalExecutionResult(
            **modified_args(args, incremental=[])
        )
        assert result != SubsequentIncrementalExecutionResult(
            **modified_args(args, has_next=False)
        )
        assert result != SubsequentIncrementalExecutionResult(
            **modified_args(args, extensions={"baz": 1})
        )
        assert result == tuple(args.values())
        assert result == tuple(args.values())[:3]
        assert result == tuple(args.values())[:2]
        assert result != tuple(args.values())[:1]
        assert result != (incremental, False)
        assert result == {
            "hasNext": True,
            "pending": pending,
            "incremental": incremental,
            "completed": completed,
            "extensions": {"baz": 2},
        }
        assert result != {
            "pending": pending,
            "incremental": incremental,
            "completed": completed,
            "extensions": {"baz": 2},
        }
        assert result != {
            "hasNext": True,
            "incremental": incremental,
            "completed": completed,
            "extensions": {"baz": 2},
        }
        assert result != {
            "hasNext": True,
            "pending": pending,
            "completed": completed,
            "extensions": {"baz": 2},
        }
        assert result != {
            "hasNext": True,
            "pending": pending,
            "incremental": incremental,
            "extensions": {"baz": 2},
        }
        assert result != {
            "hasNext": True,
            "pending": pending,
            "incremental": incremental,
            "completed": completed,
        }

    def can_print_delivery_group():
        """Can print a DeliveryGroup"""
        group = DeliveryGroup(None, None, None)
        assert str(group) == "DeliveryGroup()"
        group = DeliveryGroup(Path(None, "bar", "Bar"), "foo", group)
        assert str(group) == "DeliveryGroup(path=['bar'], label='foo', parent)"

    @pytest.mark.parametrize("early_execution", [False, True])
    async def can_defer_fragments_containing_scalar_types(early_execution):
        """Can defer fragments containing scalar types"""
        document = parse(
            """
            query HeroNameQuery {
              hero {
                id
                ...NameFragment @defer
              }
            }
            fragment NameFragment on Hero {
              name
            }
            """
        )
        result = await complete(document, enable_early_execution=early_execution)

        assert result == [
            {
                "data": {"hero": {"id": "1"}},
                "pending": [{"id": "0", "path": ["hero"]}],
                "hasNext": True,
            },
            {
                "incremental": [{"data": {"name": "Luke"}, "id": "0"}],
                "completed": [{"id": "0"}],
                "hasNext": False,
            },
        ]

    async def returns_label_from_defer_directive():
        """Returns label from defer directive"""
        document = parse(
            """
            query HeroNameQuery {
              hero {
                id
                ...NameFragment @defer(label: "defer-label")
              }
            }
            fragment NameFragment on Hero {
              name
            }
            """
        )
        result = await complete(document)

        assert result == [
            {
                "data": {"hero": {"id": "1"}},
                "pending": [{"id": "0", "path": ["hero"], "label": "defer-label"}],
                "hasNext": True,
            },
            {
                "incremental": [{"data": {"name": "Luke"}, "id": "0"}],
                "completed": [{"id": "0"}],
                "hasNext": False,
            },
        ]

    async def treats_null_defer_label_the_same_as_no_label():
        """Treats null defer label the same as no label"""
        document = parse(
            """
            query HeroNameQuery {
              hero {
                id
                ...NameFragment @defer(label: null)
              }
            }
            fragment NameFragment on Hero {
              name
            }
            """
        )
        result = await complete(document)

        assert result == [
            {
                "data": {"hero": {"id": "1"}},
                "pending": [{"id": "0", "path": ["hero"]}],
                "hasNext": True,
            },
            {
                "incremental": [{"data": {"name": "Luke"}, "id": "0"}],
                "completed": [{"id": "0"}],
                "hasNext": False,
            },
        ]

    async def can_disable_defer_using_if_argument():
        """Can disable defer using if argument"""
        document = parse(
            """
            query HeroNameQuery {
              hero {
                id
                ...NameFragment @defer(if: false)
              }
            }
            fragment NameFragment on Hero {
              name
            }
            """
        )
        result = await complete(document)

        assert result == {"data": {"hero": {"id": "1", "name": "Luke"}}}

    async def does_not_disable_defer_with_null_if_argument():
        """Does not disable defer with null if argument"""
        document = parse(
            """
            query HeroNameQuery($shouldDefer: Boolean) {
              hero {
                id
                ...NameFragment @defer(if: $shouldDefer)
              }
            }
            fragment NameFragment on Hero {
              name
            }
            """
        )
        result = await complete(document)

        assert result == [
            {
                "data": {"hero": {"id": "1"}},
                "pending": [{"id": "0", "path": ["hero"]}],
                "hasNext": True,
            },
            {
                "incremental": [{"data": {"name": "Luke"}, "id": "0"}],
                "completed": [{"id": "0"}],
                "hasNext": False,
            },
        ]

    async def does_not_execute_deferred_fragments_early_when_not_specified():
        """Does not execute deferred fragments early when not specified"""
        document = parse(
            """
            query HeroNameQuery {
              hero {
                id
                ...NameFragment @defer
              }
            }
            fragment NameFragment on Hero {
              name
            }
            """
        )

        async def resolve_id(_info):
            await sleep(0)
            order.append("slow-id")
            return hero["id"]

        def resolve_name(_info):
            order.append("fast-name")
            return hero["name"]

        order: list[str] = []
        result = await complete(
            document, {"hero": {**hero, "id": resolve_id, "name": resolve_name}}
        )

        assert result == [
            {
                "data": {
                    "hero": {
                        "id": "1",
                    },
                },
                "pending": [{"id": "0", "path": ["hero"]}],
                "hasNext": True,
            },
            {
                "incremental": [
                    {
                        "data": {
                            "name": "Luke",
                        },
                        "id": "0",
                    },
                ],
                "completed": [{"id": "0"}],
                "hasNext": False,
            },
        ]
        assert order == ["slow-id", "fast-name"]

    async def does_execute_deferred_fragments_early_when_specified():
        """Does execute deferred fragments early when specified"""
        document = parse(
            """
            query HeroNameQuery {
              hero {
                id
                ...NameFragment @defer
              }
            }
            fragment NameFragment on Hero {
              name
            }
            """
        )

        async def resolve_id(_info):
            await sleep(0)
            order.append("slow-id")
            return hero["id"]

        def resolve_name(_info):
            order.append("fast-name")
            return hero["name"]

        order: list[str] = []
        result = await complete(
            document,
            {"hero": {**hero, "id": resolve_id, "name": resolve_name}},
            enable_early_execution=True,
        )

        assert result == [
            {
                "data": {
                    "hero": {
                        "id": "1",
                    },
                },
                "pending": [{"id": "0", "path": ["hero"]}],
                "hasNext": True,
            },
            {
                "incremental": [
                    {
                        "data": {
                            "name": "Luke",
                        },
                        "id": "0",
                    },
                ],
                "completed": [{"id": "0"}],
                "hasNext": False,
            },
        ]
        assert order == ["fast-name", "slow-id"]

    async def throws_an_error_for_defer_directive_with_non_string_label():
        """Throws an error for @defer directive with non-string label"""
        document = parse(
            """
            query Deferred {
              ... @defer(label: 42) { hero { id } }
            }
            """
        )
        result = await complete(document)

        assert result == {
            "data": None,
            "errors": [
                {
                    "locations": [{"column": 33, "line": 3}],
                    "message": "Argument 'label' has invalid value:"
                    " String cannot represent a non string value: 42",
                }
            ],
        }

    @pytest.mark.parametrize("early_execution", [False, True])
    async def can_defer_fragments_on_the_top_level_query_field(early_execution):
        """Can defer fragments on the top level Query field"""
        document = parse(
            """
            query HeroNameQuery {
              ...QueryFragment @defer(label: "DeferQuery")
            }
            fragment QueryFragment on Query {
              hero {
                id
              }
            }
            """
        )
        result = await complete(document, enable_early_execution=early_execution)

        assert result == [
            {
                "data": {},
                "pending": [{"id": "0", "path": [], "label": "DeferQuery"}],
                "hasNext": True,
            },
            {
                "incremental": [{"data": {"hero": {"id": "1"}}, "id": "0"}],
                "completed": [{"id": "0"}],
                "hasNext": False,
            },
        ]

    async def can_defer_fragments_with_errors_on_the_top_level_query_field():
        """Can defer fragments with errors on the top level Query field"""
        document = parse(
            """
            query HeroNameQuery {
              ...QueryFragment @defer(label: "DeferQuery")
            }
            fragment QueryFragment on Query {
              hero {
                name
              }
            }
            """
        )
        result = await complete(document, {"hero": {**hero, "name": Resolvers.bad}})

        assert result == [
            {
                "data": {},
                "pending": [{"id": "0", "path": [], "label": "DeferQuery"}],
                "hasNext": True,
            },
            {
                "incremental": [
                    {
                        "data": {"hero": {"name": None}},
                        "errors": [
                            {
                                "message": "bad",
                                "locations": [{"column": 17, "line": 7}],
                                "path": ["hero", "name"],
                            }
                        ],
                        "id": "0",
                    }
                ],
                "completed": [{"id": "0"}],
                "hasNext": False,
            },
        ]

    async def can_defer_a_fragment_within_an_already_deferred_fragment():
        """Can defer a fragment within an already deferred fragment"""
        document = parse(
            """
            query HeroNameQuery {
              hero {
                ...TopFragment @defer(label: "DeferTop")
              }
            }
            fragment TopFragment on Hero {
              id
              ...NestedFragment @defer(label: "DeferNested")
            }
            fragment NestedFragment on Hero {
              friends {
                name
              }
            }
            """
        )
        result = await complete(document)

        assert result == [
            {
                "data": {"hero": {}},
                "pending": [{"id": "0", "path": ["hero"], "label": "DeferTop"}],
                "hasNext": True,
            },
            {
                "pending": [{"id": "1", "path": ["hero"], "label": "DeferNested"}],
                "incremental": [
                    {"data": {"id": "1"}, "id": "0"},
                    {
                        "data": {
                            "friends": [
                                {"name": "Han"},
                                {"name": "Leia"},
                                {"name": "C-3PO"},
                            ]
                        },
                        "id": "1",
                    },
                ],
                "completed": [{"id": "0"}, {"id": "1"}],
                "hasNext": False,
            },
        ]

    async def can_defer_a_fragment_that_is_also_not_deferred_with_deferred_first():
        """Can defer a fragment that is also not deferred, deferred fragment is first"""
        document = parse(
            """
            query HeroNameQuery {
              hero {
                ...TopFragment @defer(label: "DeferTop")
                ...TopFragment
              }
            }
            fragment TopFragment on Hero {
              name
            }
            """
        )
        result = await complete(document)

        assert result == {"data": {"hero": {"name": "Luke"}}}

    async def can_defer_a_fragment_that_is_also_not_deferred_with_non_deferred_first():
        """Can defer a fragment that is also not deferred, non-deferred first

        Can defer a fragment that is also not deferred, non-deferred fragment is first.
        """
        document = parse(
            """
            query HeroNameQuery {
              hero {
                ...TopFragment
                ...TopFragment @defer(label: "DeferTop")
              }
            }
            fragment TopFragment on Hero {
              name
            }
            """
        )
        result = await complete(document)

        assert result == {"data": {"hero": {"name": "Luke"}}}

    async def can_defer_same_fragment_with_different_labels():
        """Can defer same fragment with different labels"""
        document = parse(
            """
            query HeroNameQuery {
              hero {
                ...TopFragment @defer(label: "DeferTop1")
                ...TopFragment @defer(label: "DeferTop2")
              }
            }
            fragment TopFragment on Hero {
              name
            }
            """
        )
        result = await complete(document)

        assert result == [
            {
                "data": {"hero": {}},
                "pending": [
                    {"id": "0", "path": ["hero"], "label": "DeferTop1"},
                    {"id": "1", "path": ["hero"], "label": "DeferTop2"},
                ],
                "hasNext": True,
            },
            {
                "incremental": [{"data": {"name": "Luke"}, "id": "0"}],
                "completed": [{"id": "0"}, {"id": "1"}],
                "hasNext": False,
            },
        ]

    async def can_defer_same_fragment_with_unlabeled_sibling_defers():
        """Can defer same fragment with unlabeled sibling defers"""
        document = parse(
            """
            query HeroNameQuery {
              hero {
                ...TopFragment @defer
                ...TopFragment @defer
              }
            }
            fragment TopFragment on Hero {
              name
            }
            """
        )
        result = await complete(document)

        assert result == [
            {
                "data": {"hero": {}},
                "pending": [
                    {"id": "0", "path": ["hero"]},
                    {"id": "1", "path": ["hero"]},
                ],
                "hasNext": True,
            },
            {
                "incremental": [{"data": {"name": "Luke"}, "id": "0"}],
                "completed": [{"id": "0"}, {"id": "1"}],
                "hasNext": False,
            },
        ]

    async def can_defer_an_inline_fragment():
        """Can defer an inline fragment"""
        document = parse(
            """
            query HeroNameQuery {
              hero {
                id
                ... on Hero @defer(label: "InlineDeferred") {
                  name
                }
              }
            }
            """
        )
        result = await complete(document)

        assert result == [
            {
                "data": {"hero": {"id": "1"}},
                "pending": [{"id": "0", "path": ["hero"], "label": "InlineDeferred"}],
                "hasNext": True,
            },
            {
                "incremental": [{"data": {"name": "Luke"}, "id": "0"}],
                "completed": [{"id": "0"}],
                "hasNext": False,
            },
        ]

    async def does_not_emit_empty_defer_fragments():
        """Does not emit empty defer fragments"""
        document = parse(
            """
            query HeroNameQuery {
              hero {
                ... @defer {
                  name @skip(if: true)
                }
              }
            }
            fragment TopFragment on Hero {
              name
            }
            """
        )
        result = await complete(document)

        assert result == {"data": {"hero": {}}}

    async def emits_children_of_empty_defer_fragments():
        """Emits children of empty defer fragments"""
        document = parse(
            """
            query HeroNameQuery {
              hero {
                ... @defer {
                  ... @defer {
                    name
                  }
                }
              }
            }
            """
        )
        result = await complete(document)

        assert result == [
            {
                "data": {"hero": {}},
                "pending": [{"id": "0", "path": ["hero"]}],
                "hasNext": True,
            },
            {
                "incremental": [{"data": {"name": "Luke"}, "id": "0"}],
                "completed": [{"id": "0"}],
                "hasNext": False,
            },
        ]

    async def separately_emits_defer_fragments_different_labels_varying_fields():
        """Separately emits defer fragments with different labels with varying fields

        Can separately emit defer fragments with different labels with varying fields.
        """
        document = parse(
            """
            query HeroNameQuery {
              hero {
                ... @defer(label: "DeferID") {
                  id
                }
                ... @defer(label: "DeferName") {
                  name
                }
              }
            }
            """
        )
        result = await complete(document)

        assert result == [
            {
                "data": {"hero": {}},
                "pending": [
                    {"id": "0", "path": ["hero"], "label": "DeferID"},
                    {"id": "1", "path": ["hero"], "label": "DeferName"},
                ],
                "hasNext": True,
            },
            {
                "incremental": [
                    {"data": {"id": "1"}, "id": "0"},
                    {"data": {"name": "Luke"}, "id": "1"},
                ],
                "completed": [{"id": "0"}, {"id": "1"}],
                "hasNext": False,
            },
        ]

    async def separately_emits_defer_fragments_different_labels_varying_subfields():
        """Separately emits defer fragments with different labels, varying subfields

        Can separately emit defer fragments with different labels with varying fields.
        """
        document = parse(
            """
            query HeroNameQuery {
              ... @defer(label: "DeferID") {
                hero {
                  id
                }
              }
              ... @defer(label: "DeferName") {
                hero {
                  name
                }
              }
            }
            """
        )
        result = await complete(document)

        assert result == [
            {
                "data": {},
                "pending": [
                    {"id": "0", "path": [], "label": "DeferID"},
                    {"id": "1", "path": [], "label": "DeferName"},
                ],
                "hasNext": True,
            },
            {
                "incremental": [
                    {"data": {"hero": {}}, "id": "0"},
                    {"data": {"id": "1"}, "id": "0", "subPath": ["hero"]},
                    {"data": {"name": "Luke"}, "id": "1", "subPath": ["hero"]},
                ],
                "completed": [{"id": "0"}, {"id": "1"}],
                "hasNext": False,
            },
        ]

    async def separately_emits_defer_fragments_different_labels_var_subfields_async():
        """Separately emits defer fragments, different labels, varying subfields, async

        Separately emits defer fragments with different labels with varying subfields
        that return awaitables.
        """
        document = parse(
            """
            query HeroNameQuery {
              ... @defer(label: "DeferID") {
                hero {
                  id
                }
              }
              ... @defer(label: "DeferName") {
                hero {
                  name
                }
              }
            }
            """
        )

        async def resolve(value):
            return value

        result = await complete(
            document,
            {
                "hero": {
                    "id": lambda _info: resolve(1),
                    "name": lambda _info: resolve("Luke"),
                }
            },
        )

        assert result == [
            {
                "data": {},
                "pending": [
                    {"id": "0", "path": [], "label": "DeferID"},
                    {"id": "1", "path": [], "label": "DeferName"},
                ],
                "hasNext": True,
            },
            {
                "incremental": [
                    {"data": {"hero": {}}, "id": "0"},
                    {"data": {"id": "1"}, "id": "0", "subPath": ["hero"]},
                    {"data": {"name": "Luke"}, "id": "1", "subPath": ["hero"]},
                ],
                "completed": [{"id": "0"}, {"id": "1"}],
                "hasNext": False,
            },
        ]

    async def separately_emits_defer_fragments_var_subfields_same_prio_diff_level():
        """Separately emits defer fragments, varying subfields, same prio, diff level

        Separately emits defer fragments with varying subfields of same priorities
        but different level of defers.
        """
        document = parse(
            """
            query HeroNameQuery {
              hero {
                ... @defer(label: "DeferID") {
                  id
                }
              }
              ... @defer(label: "DeferName") {
                hero {
                  name
                }
              }
            }
            """
        )
        result = await complete(document)

        assert result == [
            {
                "data": {"hero": {}},
                "pending": [
                    {"id": "0", "path": ["hero"], "label": "DeferID"},
                    {"id": "1", "path": [], "label": "DeferName"},
                ],
                "hasNext": True,
            },
            {
                "incremental": [
                    {"data": {"id": "1"}, "id": "0"},
                    {"data": {"name": "Luke"}, "id": "1", "subPath": ["hero"]},
                ],
                "completed": [{"id": "0"}, {"id": "1"}],
                "hasNext": False,
            },
        ]

    async def does_not_skip_non_deferred_fragments_when_deferred_by_parent_defer():
        """Does not skip non-deferred fragments when deferred by parent defer

        Does not skip non-deferred fragments when a fragment is deferred by parent
        defer.
        """
        document = parse(
            """
            query HeroNameQuery {
              hero {
                ... @defer(label: "DeferID") {
                  ...F
                }
                ...F
              }
            }
            fragment F on Hero {
              name
            }
            """
        )
        result = await complete(document)

        assert result == {"data": {"hero": {"name": "Luke"}}}

    async def separately_emits_nested_defer_frags_var_subfields_same_prio_diff_level():
        """Separately emits nested defer frags, var subfields, same prio, diff level

        Separately emits nested defer fragments with varying subfields of same
        priorities but different level of defers.
        """
        document = parse(
            """
            query HeroNameQuery {
              ... @defer(label: "DeferName") {
                hero {
                  name
                  ... @defer(label: "DeferID") {
                    id
                  }
                }
              }
            }
            """
        )
        result = await complete(document)

        assert result == [
            {
                "data": {},
                "pending": [{"id": "0", "path": [], "label": "DeferName"}],
                "hasNext": True,
            },
            {
                "pending": [{"id": "1", "path": ["hero"], "label": "DeferID"}],
                "incremental": [
                    {"data": {"hero": {"name": "Luke"}}, "id": "0"},
                    {"data": {"id": "1"}, "id": "1"},
                ],
                "completed": [{"id": "0"}, {"id": "1"}],
                "hasNext": False,
            },
        ]

    async def initiates_deferred_grouped_field_sets_only_if_released_as_pending():
        """Initiates deferred grouped field sets only if released as pending

        Initiates deferred grouped field sets only if they have been released
        as pending.
        """
        document = parse(
            """
            query {
              ... @defer {
                a {
                  ... @defer {
                    b {
                      c { d }
                    }
                  }
                }
              }
              ... @defer {
                a {
                  someField
                  ... @defer {
                    b {
                      e { f }
                    }
                  }
                }
              }
            }
            """
        )

        slow_field_event = Event()
        c_resolver_called = False
        e_resolver_called = False

        async def resolve_slow_field(_info):
            await slow_field_event.wait()
            return "someField"

        def resolve_c(_info):
            nonlocal c_resolver_called
            c_resolver_called = True
            return {"d": "d"}

        def resolve_e(_info):
            nonlocal e_resolver_called
            e_resolver_called = True
            return {"f": "f"}

        execute_result = experimental_execute_incrementally(
            schema,
            document,
            root_value={
                "a": {
                    "someField": resolve_slow_field,
                    "b": {
                        "c": resolve_c,
                        "e": resolve_e,
                    },
                }
            },
            enable_early_execution=False,
        )

        assert isinstance(execute_result, ExperimentalIncrementalExecutionResults)

        result1 = execute_result.initial_result
        assert result1.formatted == {
            "data": {},
            "pending": [{"id": "0", "path": []}, {"id": "1", "path": []}],
            "hasNext": True,
        }

        iterator = execute_result.subsequent_results

        assert c_resolver_called is False
        assert e_resolver_called is False

        result2 = await anext(iterator)
        assert result2.formatted == {
            "pending": [{"id": "2", "path": ["a"]}],
            "incremental": [
                {"data": {"a": {}}, "id": "0"},
                {"data": {"b": {}}, "id": "2"},
                {"data": {"c": {"d": "d"}}, "id": "2", "subPath": ["b"]},
            ],
            "completed": [{"id": "0"}, {"id": "2"}],
            "hasNext": True,
        }

        assert c_resolver_called is True
        assert e_resolver_called is False

        slow_field_event.set()

        result3 = await anext(iterator)
        assert result3.formatted == {
            "pending": [{"id": "3", "path": ["a"]}],
            "incremental": [
                {"data": {"someField": "someField"}, "id": "1", "subPath": ["a"]},
                {"data": {"e": {"f": "f"}}, "id": "3", "subPath": ["b"]},
            ],
            "completed": [{"id": "1"}, {"id": "3"}],
            "hasNext": False,
        }

        assert e_resolver_called is True

        with pytest.raises(StopAsyncIteration):
            await anext(iterator)

    async def initiates_unique_deferred_grouped_field_sets_after_sibling_defers():
        """Initiates unique deferred grouped field sets after sibling defers.

        Initiates unique deferred grouped field sets after those that are common
        to sibling defers.
        """
        document = parse(
            """
            query {
              ... @defer {
                a {
                  ... @defer {
                    b {
                      c { d }
                    }
                  }
                }
              }
              ... @defer {
                a {
                  ... @defer {
                    b {
                      c { d }
                      e { f }
                    }
                  }
                }
              }
            }
            """
        )

        c_event = Event()
        c_resolver_called = False
        e_resolver_called = False

        async def resolve_c(_info):
            nonlocal c_resolver_called
            c_resolver_called = True
            await c_event.wait()
            return {"d": "d"}

        def resolve_e(_info):
            nonlocal e_resolver_called
            e_resolver_called = True
            return {"f": "f"}

        execute_result = experimental_execute_incrementally(
            schema,
            document,
            root_value={
                "a": {
                    "b": {
                        "c": resolve_c,
                        "e": resolve_e,
                    }
                }
            },
            enable_early_execution=False,
        )

        assert isinstance(execute_result, ExperimentalIncrementalExecutionResults)

        result1 = execute_result.initial_result
        assert result1.formatted == {
            "data": {},
            "pending": [{"id": "0", "path": []}, {"id": "1", "path": []}],
            "hasNext": True,
        }

        iterator = execute_result.subsequent_results

        assert c_resolver_called is False
        assert e_resolver_called is False

        result2 = await anext(iterator)
        assert result2.formatted == {
            "pending": [{"id": "2", "path": ["a"]}, {"id": "3", "path": ["a"]}],
            "incremental": [{"data": {"a": {}}, "id": "0"}],
            "completed": [{"id": "0"}, {"id": "1"}],
            "hasNext": True,
        }

        await sleep(0)  # let resolve_c start and suspend at c_event.wait()
        c_event.set()

        assert c_resolver_called is True
        assert e_resolver_called is False

        result3 = await anext(iterator)
        assert result3.formatted == {
            "incremental": [
                {"data": {"b": {"c": {"d": "d"}}}, "id": "2"},
                {"data": {"e": {"f": "f"}}, "id": "3", "subPath": ["b"]},
            ],
            "completed": [{"id": "2"}, {"id": "3"}],
            "hasNext": False,
        }

        with pytest.raises(StopAsyncIteration):
            await anext(iterator)

    async def can_deduplicate_multiple_defers_on_the_same_object():
        """Can deduplicate multiple defers on the same object"""
        document = parse(
            """
            query {
              hero {
                friends {
                  ... @defer {
                    ...FriendFrag
                    ... @defer {
                      ...FriendFrag
                      ... @defer {
                        ...FriendFrag
                        ... @defer {
                          ...FriendFrag
                        }
                      }
                    }
                  }
                }
              }
            }

            fragment FriendFrag on Friend {
              id
              name
            }
            """
        )
        result = await complete(document)

        assert result == [
            {
                "data": {"hero": {"friends": [{}, {}, {}]}},
                "pending": [
                    {"id": "0", "path": ["hero", "friends", 0]},
                    {"id": "1", "path": ["hero", "friends", 1]},
                    {"id": "2", "path": ["hero", "friends", 2]},
                ],
                "hasNext": True,
            },
            {
                "incremental": [
                    {"data": {"id": "2", "name": "Han"}, "id": "0"},
                    {"data": {"id": "3", "name": "Leia"}, "id": "1"},
                    {"data": {"id": "4", "name": "C-3PO"}, "id": "2"},
                ],
                "completed": [{"id": "0"}, {"id": "1"}, {"id": "2"}],
                "hasNext": False,
            },
        ]

    async def deduplicates_fields_present_in_the_initial_payload():
        """Deduplicates fields present in the initial payload"""
        document = parse(
            """
            query {
              hero {
                nestedObject {
                  deeperObject {
                    foo
                  }
                }
                anotherNestedObject {
                  deeperObject {
                    foo
                  }
                }
                ... @defer {
                  nestedObject {
                    deeperObject {
                      bar
                    }
                  }
                  anotherNestedObject {
                    deeperObject {
                      foo
                    }
                  }
                }
              }
            }
            """
        )
        result = await complete(
            document,
            {
                "hero": {
                    "nestedObject": {"deeperObject": {"foo": "foo", "bar": "bar"}},
                    "anotherNestedObject": {"deeperObject": {"foo": "foo"}},
                }
            },
        )

        assert result == [
            {
                "data": {
                    "hero": {
                        "nestedObject": {"deeperObject": {"foo": "foo"}},
                        "anotherNestedObject": {"deeperObject": {"foo": "foo"}},
                    }
                },
                "pending": [{"id": "0", "path": ["hero"]}],
                "hasNext": True,
            },
            {
                "incremental": [
                    {
                        "data": {"bar": "bar"},
                        "id": "0",
                        "subPath": ["nestedObject", "deeperObject"],
                    },
                ],
                "completed": [{"id": "0"}],
                "hasNext": False,
            },
        ]

    async def deduplicates_fields_present_in_a_parent_defer_payload():
        """Deduplicates fields present in a parent defer payload"""
        document = parse(
            """
            query {
              hero {
                ... @defer {
                  nestedObject {
                    deeperObject {
                      foo
                      ... @defer {
                        foo
                        bar
                      }
                    }
                  }
                }
              }
            }
            """
        )
        result = await complete(
            document,
            {"hero": {"nestedObject": {"deeperObject": {"foo": "foo", "bar": "bar"}}}},
        )

        assert result == [
            {
                "data": {"hero": {}},
                "pending": [{"id": "0", "path": ["hero"]}],
                "hasNext": True,
            },
            {
                "pending": [
                    {"id": "1", "path": ["hero", "nestedObject", "deeperObject"]}
                ],
                "incremental": [
                    {
                        "data": {"nestedObject": {"deeperObject": {"foo": "foo"}}},
                        "id": "0",
                    },
                    {"data": {"bar": "bar"}, "id": "1"},
                ],
                "completed": [{"id": "0"}, {"id": "1"}],
                "hasNext": False,
            },
        ]

    async def deduplicates_fields_with_deferred_fragments_at_multiple_levels():
        """Deduplicates fields with deferred fragments at multiple levels"""
        document = parse(
            """
            query {
              hero {
                nestedObject {
                  deeperObject {
                    foo
                  }
                }
                ... @defer {
                  nestedObject {
                    deeperObject {
                      foo
                      bar
                    }
                    ... @defer {
                      deeperObject {
                        foo
                        bar
                        baz
                        ... @defer {
                          foo
                          bar
                          baz
                          bak
                        }
                      }
                    }
                  }
                }
              }
            }
            """
        )
        result = await complete(
            document,
            {
                "hero": {
                    "nestedObject": {
                        "deeperObject": {
                            "foo": "foo",
                            "bar": "bar",
                            "baz": "baz",
                            "bak": "bak",
                        }
                    }
                }
            },
        )

        assert result == [
            {
                "data": {
                    "hero": {
                        "nestedObject": {
                            "deeperObject": {
                                "foo": "foo",
                            },
                        },
                    },
                },
                "pending": [{"id": "0", "path": ["hero"]}],
                "hasNext": True,
            },
            {
                "pending": [
                    {"id": "1", "path": ["hero", "nestedObject"]},
                    {"id": "2", "path": ["hero", "nestedObject", "deeperObject"]},
                ],
                "incremental": [
                    {
                        "data": {"bar": "bar"},
                        "id": "0",
                        "subPath": ["nestedObject", "deeperObject"],
                    },
                    {
                        "data": {"baz": "baz"},
                        "id": "1",
                        "subPath": ["deeperObject"],
                    },
                    {
                        "data": {"bak": "bak"},
                        "id": "2",
                    },
                ],
                "completed": [{"id": "0"}, {"id": "1"}, {"id": "2"}],
                "hasNext": False,
            },
        ]

    async def deduplicates_fields_from_deferred_fragments_branches_same_level():
        """Deduplicates multiple fields from deferred fragments, branches same level

        Deduplicates multiple fields from deferred fragments from different branches
        occurring at the same level.
        """
        document = parse(
            """
            query {
              hero {
                nestedObject {
                  deeperObject {
                    ... @defer {
                      foo
                    }
                  }
                }
                ... @defer {
                  nestedObject {
                    deeperObject {
                      ... @defer {
                        foo
                        bar
                      }
                    }
                  }
                }
              }
            }
            """
        )
        result = await complete(
            document,
            {"hero": {"nestedObject": {"deeperObject": {"foo": "foo", "bar": "bar"}}}},
        )

        assert result == [
            {
                "data": {"hero": {"nestedObject": {"deeperObject": {}}}},
                "pending": [
                    {"id": "0", "path": ["hero", "nestedObject", "deeperObject"]},
                    {"id": "1", "path": ["hero", "nestedObject", "deeperObject"]},
                ],
                "hasNext": True,
            },
            {
                "incremental": [
                    {"data": {"foo": "foo"}, "id": "0"},
                    {"data": {"bar": "bar"}, "id": "1"},
                ],
                "completed": [{"id": "0"}, {"id": "1"}],
                "hasNext": False,
            },
        ]

    async def deduplicates_fields_from_deferred_fragments_branches_multi_levels():
        """Deduplicates fields from deferred fragments, branches at multiple levels

        Deduplicate fields with deferred fragments in different branches at multiple
        non-overlapping levels.
        """
        document = parse(
            """
            query {
              a {
                b {
                  c {
                    d
                  }
                  ... @defer {
                    e {
                      f
                    }
                  }
                }
              }
              ... @defer {
                a {
                  b {
                    e {
                      f
                    }
                  }
                }
                g {
                  h
                }
              }
            }
            """
        )
        result = await complete(
            document,
            {"a": {"b": {"c": {"d": "d"}, "e": {"f": "f"}}}, "g": {"h": "h"}},
        )

        assert result == [
            {
                "data": {"a": {"b": {"c": {"d": "d"}}}},
                "pending": [{"id": "0", "path": ["a", "b"]}, {"id": "1", "path": []}],
                "hasNext": True,
            },
            {
                "incremental": [
                    {"data": {"e": {"f": "f"}}, "id": "0"},
                    {"data": {"g": {"h": "h"}}, "id": "1"},
                ],
                "completed": [{"id": "0"}, {"id": "1"}],
                "hasNext": False,
            },
        ]

    async def correctly_bundles_varying_subfields_ignore_masked():
        """Correctly bundles varying subfields, ignoring masked fields.

        Correctly bundles varying subfields into incremental data records
        unique by defer combination,
        ignoring fields in a fragment masked by a parent defer.
        """
        document = parse(
            """
            query HeroNameQuery {
              ... @defer {
              hero {
                  id
                }
              }
              ... @defer {
                hero {
                  name
                  shouldBeWithNameDespiteAdditionalDefer: name
                  ... @defer {
                    shouldBeWithNameDespiteAdditionalDefer: name
                  }
                }
              }
            }
            """
        )
        result = await complete(document)

        assert result == [
            {
                "data": {},
                "pending": [
                    {"id": "0", "path": []},
                    {"id": "1", "path": []},
                ],
                "hasNext": True,
            },
            {
                "incremental": [
                    {
                        "data": {"hero": {}},
                        "id": "0",
                    },
                    {
                        "data": {"id": "1"},
                        "id": "0",
                        "subPath": ["hero"],
                    },
                    {
                        "data": {
                            "name": "Luke",
                            "shouldBeWithNameDespiteAdditionalDefer": "Luke",
                        },
                        "id": "1",
                        "subPath": ["hero"],
                    },
                ],
                "completed": [{"id": "0"}, {"id": "1"}],
                "hasNext": False,
            },
        ]

    async def nulls_cross_defer_boundaries_null_first():
        """Nulls cross defer boundaries, null first"""
        document = parse(
            """
            query {
              ... @defer {
                a {
                  someField
                  b {
                    c {
                      nonNullErrorField
                    }
                  }
                }
              }
              a {
                ... @defer {
                  b {
                    c {
                      d
                    }
                  }
                }
              }
            }
            """
        )
        result = await complete(
            document,
            {"a": {"b": {"c": {"d": "d"}}, "someField": "someField"}},
        )

        assert result == [
            {
                "data": {"a": {}},
                "pending": [{"id": "0", "path": ["a"]}, {"id": "1", "path": []}],
                "hasNext": True,
            },
            {
                "incremental": [
                    {"data": {"b": {"c": {}}}, "id": "0"},
                    {"data": {"d": "d"}, "id": "0", "subPath": ["b", "c"]},
                ],
                "completed": [
                    {
                        "id": "1",
                        "errors": [
                            {
                                "message": "Cannot return null"
                                " for non-nullable field c.nonNullErrorField.",
                                "locations": [{"line": 8, "column": 23}],
                                "path": ["a", "b", "c", "nonNullErrorField"],
                            },
                        ],
                    },
                    {"id": "0"},
                ],
                "hasNext": False,
            },
        ]

    async def handles_multiple_erroring_deferred_grouped_field_sets():
        """Handles multiple erroring deferred grouped field sets"""
        document = parse(
            """
            query {
              ... @defer {
                a {
                  b {
                    c {
                      someError: nonNullErrorField
                    }
                  }
                }
              }
              ... @defer {
                a {
                  b {
                    c {
                      anotherError: nonNullErrorField
                    }
                  }
                }
              }
            }
            """
        )
        result = await complete(
            document,
            {"a": {"b": {"c": {"nonNullErrorField": None}}}},
        )
        assert result == [
            {
                "data": {},
                "pending": [
                    {"id": "0", "path": []},
                    {"id": "1", "path": []},
                ],
                "hasNext": True,
            },
            {
                "completed": [
                    {
                        "id": "0",
                        "errors": [
                            {
                                "message": "Cannot return null"
                                " for non-nullable field c.nonNullErrorField.",
                                "locations": [{"line": 7, "column": 23}],
                                "path": ["a", "b", "c", "someError"],
                            },
                        ],
                    },
                    {
                        "id": "1",
                        "errors": [
                            {
                                "message": "Cannot return null"
                                " for non-nullable field c.nonNullErrorField.",
                                "locations": [{"line": 16, "column": 23}],
                                "path": ["a", "b", "c", "anotherError"],
                            },
                        ],
                    },
                ],
                "hasNext": False,
            },
        ]

    async def handles_multiple_erroring_deferred_grouped_field_sets_for_same_fragment():
        """Handles multiple erroring deferred grouped field sets for same fragment"""
        document = parse(
            """
            query {
              ... @defer {
                a {
                  b {
                    someC: c {
                      d: d
                    }
                    anotherC: c {
                      d: d
                    }
                  }
                }
              }
              ... @defer {
                a {
                  b {
                    someC: c {
                      someError: nonNullErrorField
                    }
                    anotherC: c {
                      anotherError: nonNullErrorField
                    }
                  }
                }
              }
            }
            """
        )
        result = await complete(
            document,
            {"a": {"b": {"c": {"d": "d", "nonNullErrorField": None}}}},
        )
        assert result == [
            {
                "data": {},
                "pending": [
                    {"id": "0", "path": []},
                    {"id": "1", "path": []},
                ],
                "hasNext": True,
            },
            {
                "incremental": [
                    {
                        "data": {"a": {"b": {"someC": {}, "anotherC": {}}}},
                        "id": "0",
                    },
                    {
                        "data": {"d": "d"},
                        "id": "0",
                        "subPath": ["a", "b", "someC"],
                    },
                    {
                        "data": {"d": "d"},
                        "id": "0",
                        "subPath": ["a", "b", "anotherC"],
                    },
                ],
                "completed": [
                    {
                        "id": "1",
                        "errors": [
                            {
                                "message": "Cannot return null"
                                " for non-nullable field c.nonNullErrorField.",
                                "locations": [{"line": 19, "column": 23}],
                                "path": ["a", "b", "someC", "someError"],
                            },
                        ],
                    },
                    {"id": "0"},
                ],
                "hasNext": False,
            },
        ]

    async def nulls_cross_defer_boundaries_value_first():
        """Nulls cross defer boundaries, value first"""
        document = parse(
            """
            query {
              ... @defer {
                a {
                  b {
                    c {
                      d
                    }
                  }
                }
              }
              a {
                ... @defer {
                  someField
                  b {
                    c {
                      nonNullErrorField
                    }
                  }
                }
              }
            }
            """
        )
        result = await complete(
            document,
            {
                "a": {
                    "b": {"c": {"d": "d"}, "nonNullErrorFIeld": None},
                    "someField": "someField",
                }
            },
        )

        assert result == [
            {
                "data": {"a": {}},
                "pending": [{"id": "0", "path": ["a"]}, {"id": "1", "path": []}],
                "hasNext": True,
            },
            {
                "incremental": [
                    {"data": {"b": {"c": {}}}, "id": "0"},
                    {"data": {"d": "d"}, "id": "1", "subPath": ["a", "b", "c"]},
                ],
                "completed": [
                    {"id": "1"},
                    {
                        "id": "0",
                        "errors": [
                            {
                                "message": "Cannot return null"
                                " for non-nullable field c.nonNullErrorField.",
                                "locations": [{"line": 17, "column": 23}],
                                "path": ["a", "b", "c", "nonNullErrorField"],
                            },
                        ],
                    },
                ],
                "hasNext": False,
            },
        ]

    async def nulls_cross_defer_boundaries_failed_fragment_with_slower_shared_groups():
        """Nulls cross defer boundaries, failed fragment with slower shared children

        Nulls cross defer boundaries, failed fragment with slower shared child
        execution groups.
        """
        document = parse(
            """
            query {
              ... @defer {
                a {
                  someField
                  nonNullErrorField
                  b {
                    c {
                      d
                    }
                  }
                }
              }
              a {
                ... @defer {
                  someField
                  b {
                    e {
                      f
                    }
                  }
                }
              }
            }
            """
        )

        async def some_field(_info):
            return "someField"

        result = await complete(
            document,
            {"a": {"b": {"c": {"d": "d"}, "e": {"f": "f"}}, "someField": some_field}},
        )
        assert result == [
            {
                "data": {"a": {}},
                "pending": [{"id": "0", "path": ["a"]}, {"id": "1", "path": []}],
                "hasNext": True,
            },
            {
                "completed": [
                    {
                        "id": "1",
                        "errors": [
                            {
                                "message": "Cannot return null"
                                " for non-nullable field a.nonNullErrorField.",
                                "locations": [{"line": 6, "column": 19}],
                                "path": ["a", "nonNullErrorField"],
                            },
                        ],
                    },
                ],
                "hasNext": True,
            },
            {
                "incremental": [
                    {"data": {"b": {}, "someField": "someField"}, "id": "0"},
                    {"data": {"e": {"f": "f"}}, "id": "0", "subPath": ["b"]},
                ],
                "completed": [{"id": "0"}],
                "hasNext": False,
            },
        ]

    async def announces_a_nested_fragment_before_completing_its_shared_failure():
        """Announces a nested fragment before completing its shared failure"""
        document = parse(
            """
            {
              hero {
                ... @defer(label: "R") {
                  nonNullName
                }
                ... @defer(label: "P") {
                  name
                  ... @defer(label: "C") {
                    nonNullName
                  }
                }
              }
            }
            """
        )
        result = await complete(
            document, {"hero": {"name": "Luke", "nonNullName": None}}
        )

        assert result == [
            {
                "data": {"hero": {}},
                "pending": [
                    {"id": "0", "path": ["hero"], "label": "R"},
                    {"id": "1", "path": ["hero"], "label": "P"},
                ],
                "hasNext": True,
            },
            {
                "pending": [{"id": "2", "path": ["hero"], "label": "C"}],
                "incremental": [{"data": {"name": "Luke"}, "id": "1"}],
                "completed": [
                    {
                        "id": "0",
                        "errors": [
                            {
                                "message": "Cannot return null"
                                " for non-nullable field Hero.nonNullName.",
                                "locations": [
                                    {"line": 5, "column": 19},
                                    {"line": 10, "column": 21},
                                ],
                                "path": ["hero", "nonNullName"],
                            },
                        ],
                    },
                    {"id": "1"},
                    {
                        "id": "2",
                        "errors": [
                            {
                                "message": "Cannot return null"
                                " for non-nullable field Hero.nonNullName.",
                                "locations": [
                                    {"line": 5, "column": 19},
                                    {"line": 10, "column": 21},
                                ],
                                "path": ["hero", "nonNullName"],
                            },
                        ],
                    },
                ],
                "hasNext": False,
            },
        ]

    async def reports_one_cached_shared_failure_when_a_nested_fragment_is_announced():
        """Reports one cached shared failure when a nested fragment is announced"""
        document = parse(
            """
            {
              hero {
                ... @defer(label: "R1") {
                  first: nonNullName
                }
                ... @defer(label: "R2") {
                  second: nonNullName
                }
                ... @defer(label: "P") {
                  name
                  ... @defer(label: "C") {
                    first: nonNullName
                    second: nonNullName
                  }
                }
              }
            }
            """
        )
        result = await complete(
            document, {"hero": {"name": "Luke", "nonNullName": None}}
        )

        assert result == [
            {
                "data": {"hero": {}},
                "pending": [
                    {"id": "0", "path": ["hero"], "label": "R1"},
                    {"id": "1", "path": ["hero"], "label": "R2"},
                    {"id": "2", "path": ["hero"], "label": "P"},
                ],
                "hasNext": True,
            },
            {
                "pending": [{"id": "3", "path": ["hero"], "label": "C"}],
                "incremental": [{"data": {"name": "Luke"}, "id": "2"}],
                "completed": [
                    {
                        "id": "0",
                        "errors": [
                            {
                                "message": "Cannot return null"
                                " for non-nullable field Hero.nonNullName.",
                                "locations": [
                                    {"line": 5, "column": 19},
                                    {"line": 13, "column": 21},
                                ],
                                "path": ["hero", "first"],
                            },
                        ],
                    },
                    {
                        "id": "1",
                        "errors": [
                            {
                                "message": "Cannot return null"
                                " for non-nullable field Hero.nonNullName.",
                                "locations": [
                                    {"line": 8, "column": 19},
                                    {"line": 14, "column": 21},
                                ],
                                "path": ["hero", "second"],
                            },
                        ],
                    },
                    {"id": "2"},
                    {
                        "id": "3",
                        "errors": [
                            {
                                "message": "Cannot return null"
                                " for non-nullable field Hero.nonNullName.",
                                "locations": [
                                    {"line": 5, "column": 19},
                                    {"line": 13, "column": 21},
                                ],
                                "path": ["hero", "first"],
                            },
                        ],
                    },
                ],
                "hasNext": False,
            },
        ]

    async def replays_cached_failures_in_field_order_after_child_work_succeeds():
        """Replays cached failures in field order after child work succeeds

        Replays cached failures in field order after independent child work succeeds.
        """
        document = parse(
            """
            {
              hero {
                ... @defer(label: "P") {
                  name
                  ... @defer(label: "C") {
                    id
                    first: nonNullName
                    second: nonNullName
                  }
                }
                ... @defer(label: "R1") {
                  first: nonNullName
                }
                ... @defer(label: "R2") {
                  second: nonNullName
                }
              }
            }
            """
        )
        first_future: Future[None] = Future()
        name_future: Future[str] = Future()
        id_calls = non_null_name_calls = 0

        def id_(_info):
            nonlocal id_calls
            id_calls += 1
            return 1

        def non_null_name(info):
            nonlocal non_null_name_calls
            non_null_name_calls += 1
            return first_future if info.path.key == "first" else None

        result = experimental_execute_incrementally(
            schema,
            document,
            {"hero": {"id": id_, "name": name_future, "nonNullName": non_null_name}},
        )
        assert isinstance(result, ExperimentalIncrementalExecutionResults)

        assert result.initial_result.formatted == {
            "data": {"hero": {}},
            "pending": [
                {"id": "0", "path": ["hero"], "label": "P"},
                {"id": "1", "path": ["hero"], "label": "R1"},
                {"id": "2", "path": ["hero"], "label": "R2"},
            ],
            "hasNext": True,
        }

        iterator = result.subsequent_results

        assert (await anext(iterator)).formatted == {
            "completed": [
                {
                    "id": "2",
                    "errors": [
                        {
                            "message": "Cannot return null"
                            " for non-nullable field Hero.nonNullName.",
                            "locations": [
                                {"line": 9, "column": 21},
                                {"line": 16, "column": 19},
                            ],
                            "path": ["hero", "second"],
                        },
                    ],
                },
            ],
            "hasNext": True,
        }

        first_future.set_result(None)

        assert (await anext(iterator)).formatted == {
            "completed": [
                {
                    "id": "1",
                    "errors": [
                        {
                            "message": "Cannot return null"
                            " for non-nullable field Hero.nonNullName.",
                            "locations": [
                                {"line": 8, "column": 21},
                                {"line": 13, "column": 19},
                            ],
                            "path": ["hero", "first"],
                        },
                    ],
                },
            ],
            "hasNext": True,
        }

        name_future.set_result("Luke")

        assert (await anext(iterator)).formatted == {
            "pending": [{"id": "3", "path": ["hero"], "label": "C"}],
            "incremental": [{"data": {"name": "Luke"}, "id": "0"}],
            "completed": [
                {"id": "0"},
                {
                    "id": "3",
                    "errors": [
                        {
                            "message": "Cannot return null"
                            " for non-nullable field Hero.nonNullName.",
                            "locations": [
                                {"line": 8, "column": 21},
                                {"line": 13, "column": 19},
                            ],
                            "path": ["hero", "first"],
                        },
                    ],
                },
            ],
            "hasNext": False,
        }

        with pytest.raises(StopAsyncIteration):
            await anext(iterator)

        assert id_calls == 1
        assert non_null_name_calls == 2

    async def discards_deferred_descendants_discovered_after_their_parent_fails():
        """Discards deferred descendants discovered after their parent fails

        Discards deferred descendants discovered after their parent fails while
        retaining a live owner.
        """
        test_schema = build_schema(
            """
            type Query {
              bad: String!
              parent: String
              user: User
            }
            type User {
              bad: String!
            }
            """
        )
        document = parse(
            """
            {
              ... @defer(label: "P") {
                bad
                user {
                  ... @defer(label: "Empty") {
                    ... @defer(label: "Discarded") {
                      x: bad
                    }
                  }
                }
              }
              ... @defer(label: "Q") {
                parent
                user {
                  ... @defer(label: "D") {
                    x: bad
                  }
                }
              }
              ... @defer(label: "R") {
                user {
                  x: bad
                }
              }
            }
            """
        )
        user_future: Future[dict[str, None]] = Future()
        parent_future: Future[str] = Future()

        result = experimental_execute_incrementally(
            test_schema,
            document,
            {"bad": None, "parent": parent_future, "user": user_future},
        )
        assert isinstance(result, ExperimentalIncrementalExecutionResults)

        assert result.initial_result.formatted == {
            "data": {},
            "pending": [
                {"id": "0", "path": [], "label": "P"},
                {"id": "1", "path": [], "label": "Q"},
                {"id": "2", "path": [], "label": "R"},
            ],
            "hasNext": True,
        }

        iterator = result.subsequent_results

        assert (await anext(iterator)).formatted == {
            "completed": [
                {
                    "id": "0",
                    "errors": [
                        {
                            "message": "Cannot return null"
                            " for non-nullable field Query.bad.",
                            "locations": [{"line": 4, "column": 17}],
                            "path": ["bad"],
                        },
                    ],
                },
            ],
            "hasNext": True,
        }

        user_future.set_result({"bad": None})

        assert (await anext(iterator)).formatted == {
            "completed": [
                {
                    "id": "2",
                    "errors": [
                        {
                            "message": "Cannot return null"
                            " for non-nullable field User.bad.",
                            "locations": [
                                {"line": 8, "column": 23},
                                {"line": 17, "column": 21},
                                {"line": 23, "column": 19},
                            ],
                            "path": ["user", "x"],
                        },
                    ],
                },
            ],
            "hasNext": True,
        }

        parent_future.set_result("parent")

        assert (await anext(iterator)).formatted == {
            "pending": [{"id": "3", "path": ["user"], "label": "D"}],
            "incremental": [
                {"data": {"user": {}}, "id": "1"},
                {"data": {"parent": "parent"}, "id": "1"},
            ],
            "completed": [
                {"id": "1"},
                {
                    "id": "3",
                    "errors": [
                        {
                            "message": "Cannot return null"
                            " for non-nullable field User.bad.",
                            "locations": [
                                {"line": 8, "column": 23},
                                {"line": 17, "column": 21},
                                {"line": 23, "column": 19},
                            ],
                            "path": ["user", "x"],
                        },
                    ],
                },
            ],
            "hasNext": False,
        }

        with pytest.raises(StopAsyncIteration):
            await anext(iterator)

    async def ignores_late_shared_outcomes_after_a_fragment_and_descendants_fail():
        """Ignores late shared outcomes after a fragment and its descendants fail"""
        test_schema = build_schema(
            """
            type Query {
              bad: String!
              parent: String
              keep: String
              value: String
              lateBad: String!
            }
            """
        )
        document = parse(
            """
            {
              ... @defer(label: "R") {
                bad
                root: value
                descendant: value
                lateBad
              }
              ... @defer(label: "P") {
                parent
                ... @defer(label: "C") {
                  bad
                  ... @defer(label: "D") {
                    descendant: value
                    lateBad
                  }
                }
              }
              ... @defer(label: "K") {
                keep
              }
            }
            """
        )
        parent_future: Future[str] = Future()
        keep_future: Future[str] = Future()
        value_future: Future[str] = Future()
        late_future: Future[str] = Future()
        value_calls = 0

        def value(_info):
            nonlocal value_calls
            value_calls += 1
            return value_future

        result = experimental_execute_incrementally(
            test_schema,
            document,
            {
                "bad": None,
                "parent": parent_future,
                "keep": keep_future,
                "value": value,
                "lateBad": late_future,
            },
        )
        assert isinstance(result, ExperimentalIncrementalExecutionResults)

        assert result.initial_result.formatted == {
            "data": {},
            "pending": [
                {"id": "0", "path": [], "label": "R"},
                {"id": "1", "path": [], "label": "P"},
                {"id": "2", "path": [], "label": "K"},
            ],
            "hasNext": True,
        }

        iterator = result.subsequent_results

        assert (await anext(iterator)).formatted == {
            "completed": [
                {
                    "id": "0",
                    "errors": [
                        {
                            "message": "Cannot return null"
                            " for non-nullable field Query.bad.",
                            "locations": [
                                {"line": 4, "column": 17},
                                {"line": 12, "column": 19},
                            ],
                            "path": ["bad"],
                        },
                    ],
                },
            ],
            "hasNext": True,
        }

        parent_future.set_result("parent")

        assert (await anext(iterator)).formatted == {
            "pending": [{"id": "3", "path": [], "label": "C"}],
            "incremental": [{"data": {"parent": "parent"}, "id": "1"}],
            "completed": [
                {"id": "1"},
                {
                    "id": "3",
                    "errors": [
                        {
                            "message": "Cannot return null"
                            " for non-nullable field Query.bad.",
                            "locations": [
                                {"line": 4, "column": 17},
                                {"line": 12, "column": 19},
                            ],
                            "path": ["bad"],
                        },
                    ],
                },
            ],
            "hasNext": True,
        }

        # Keep K pending while work owned by the failed fragments settles.
        # Unlike in GraphQL.js, the work is also cancelled soon after the failure.
        for _ in range(12):
            await sleep(0)
        assert value_future.cancelled()
        assert late_future.cancelled()
        await sleep(0)
        keep_future.set_result("kept")

        assert (await anext(iterator)).formatted == {
            "incremental": [{"data": {"keep": "kept"}, "id": "2"}],
            "completed": [{"id": "2"}],
            "hasNext": False,
        }

        with pytest.raises(StopAsyncIteration):
            await anext(iterator)

        assert value_calls == 2

    @pytest.mark.parametrize("early_execution", [False, True])
    async def delivers_a_buffered_shared_value_after_its_other_fragment_fails(
        early_execution,
    ):
        """Delivers a buffered shared value after its other fragment fails"""
        document = parse(
            """
            {
              hero {
                ... @defer(label: "R") {
                  nonNullName
                  id
                }
                ... @defer(label: "P") {
                  name
                  ... @defer(label: "C") {
                    id
                  }
                }
              }
            }
            """
        )
        name_future: Future[str] = Future()

        result = experimental_execute_incrementally(
            schema,
            document,
            {"hero": {"id": 1, "name": name_future, "nonNullName": None}},
            enable_early_execution=early_execution,
        )
        assert isinstance(result, ExperimentalIncrementalExecutionResults)

        assert result.initial_result.formatted == {
            "data": {"hero": {}},
            "pending": [
                {"id": "0", "path": ["hero"], "label": "R"},
                {"id": "1", "path": ["hero"], "label": "P"},
            ],
            "hasNext": True,
        }

        iterator = result.subsequent_results

        assert (await anext(iterator)).formatted == {
            "completed": [
                {
                    "id": "0",
                    "errors": [
                        {
                            "message": "Cannot return null"
                            " for non-nullable field Hero.nonNullName.",
                            "locations": [{"line": 5, "column": 19}],
                            "path": ["hero", "nonNullName"],
                        },
                    ],
                },
            ],
            "hasNext": True,
        }

        # The shared id has settled, but C still waits for P's name.
        name_future.set_result("Luke")

        assert (await anext(iterator)).formatted == {
            "pending": [{"id": "2", "path": ["hero"], "label": "C"}],
            "incremental": [
                {"data": {"name": "Luke"}, "id": "1"},
                {"data": {"id": "1"}, "id": "2"},
            ],
            "completed": [{"id": "1"}, {"id": "2"}],
            "hasNext": False,
        }

        with pytest.raises(StopAsyncIteration):
            await anext(iterator)

    async def delivers_a_shared_value_before_another_fragment_finishes_its_field():
        """Delivers a shared value before another fragment finishes its field

        Delivers a shared value before another fragment finishes its separate field.
        """
        document = parse(
            """
            {
              hero {
                ... @defer(label: "R") {
                  nonNullName
                  id
                }
                ... @defer(label: "P") {
                  name
                  ... @defer(label: "C") {
                    id
                  }
                }
              }
            }
            """
        )
        name_future: Future[str] = Future()
        non_null_name_future: Future[str] = Future()

        result = experimental_execute_incrementally(
            schema,
            document,
            {
                "hero": {
                    "id": 1,
                    "name": name_future,
                    "nonNullName": non_null_name_future,
                }
            },
        )
        assert isinstance(result, ExperimentalIncrementalExecutionResults)

        assert result.initial_result.formatted == {
            "data": {"hero": {}},
            "pending": [
                {"id": "0", "path": ["hero"], "label": "R"},
                {"id": "1", "path": ["hero"], "label": "P"},
            ],
            "hasNext": True,
        }

        iterator = result.subsequent_results

        name_future.set_result("Luke")

        assert (await anext(iterator)).formatted == {
            "pending": [{"id": "2", "path": ["hero"], "label": "C"}],
            "incremental": [
                {"data": {"name": "Luke"}, "id": "1"},
                {"data": {"id": "1"}, "id": "2"},
            ],
            "completed": [{"id": "1"}, {"id": "2"}],
            "hasNext": True,
        }

        non_null_name_future.set_result("Luke")

        assert (await anext(iterator)).formatted == {
            "incremental": [{"data": {"nonNullName": "Luke"}, "id": "0"}],
            "completed": [{"id": "0"}],
            "hasNext": False,
        }

        with pytest.raises(StopAsyncIteration):
            await anext(iterator)

    async def delivers_shared_child_data_when_second_parent_finishes_first():
        """Delivers shared child data when second parent finishes before first child

        Delivers shared child data when the second parent finishes before the first
        child.
        """
        document = parse(
            """
            {
              hero {
                ... @defer(label: "P1") {
                  name
                  ... @defer(label: "C1") {
                    id
                    friends { name }
                  }
                }
                ... @defer(label: "P2") {
                  nonNullName
                  ... @defer(label: "C2") {
                    id
                  }
                }
              }
            }
            """
        )
        name_future: Future[str] = Future()
        friends_future: Future[list[Friend]] = Future()

        result = experimental_execute_incrementally(
            schema,
            document,
            {
                "hero": {
                    "id": 1,
                    "name": "Luke",
                    "nonNullName": name_future,
                    "friends": friends_future,
                }
            },
        )
        assert isinstance(result, ExperimentalIncrementalExecutionResults)

        assert result.initial_result.formatted == {
            "data": {"hero": {}},
            "pending": [
                {"id": "0", "path": ["hero"], "label": "P1"},
                {"id": "1", "path": ["hero"], "label": "P2"},
            ],
            "hasNext": True,
        }

        iterator = result.subsequent_results

        assert (await anext(iterator)).formatted == {
            "pending": [{"id": "2", "path": ["hero"], "label": "C1"}],
            "incremental": [{"data": {"name": "Luke"}, "id": "0"}],
            "completed": [{"id": "0"}],
            "hasNext": True,
        }

        name_future.set_result("Luke")

        assert (await anext(iterator)).formatted == {
            "pending": [{"id": "3", "path": ["hero"], "label": "C2"}],
            "incremental": [
                {"data": {"nonNullName": "Luke"}, "id": "1"},
                {"data": {"id": "1"}, "id": "3"},
            ],
            "completed": [{"id": "1"}, {"id": "3"}],
            "hasNext": True,
        }

        friends_future.set_result(friends)

        assert (await anext(iterator)).formatted == {
            "incremental": [
                {
                    "data": {
                        "friends": [
                            {"name": "Han"},
                            {"name": "Leia"},
                            {"name": "C-3PO"},
                        ]
                    },
                    "id": "2",
                },
            ],
            "completed": [{"id": "2"}],
            "hasNext": False,
        }

        with pytest.raises(StopAsyncIteration):
            await anext(iterator)

    async def finishes_a_later_shared_owner_without_repeating_delivered_data():
        """Finishes a later shared owner without repeating data

        Finishes a later shared owner without repeating data delivered after
        another owner failed.
        """
        document = parse(
            """
            {
              hero {
                ... @defer(label: "R") {
                  nonNullName
                  id
                }
                ... @defer(label: "P1") {
                  name
                  ... @defer(label: "C1") {
                    id
                  }
                }
                ... @defer(label: "P2") {
                  nestedObject { name }
                  ... @defer(label: "C2") {
                    id
                    friends { name }
                  }
                }
              }
            }
            """
        )
        name_future: Future[str] = Future()
        object_future: Future[dict[str, str]] = Future()
        id_calls = 0

        def id_(_info):
            nonlocal id_calls
            id_calls += 1
            return 1

        result = experimental_execute_incrementally(
            schema,
            document,
            {
                "hero": {
                    "id": id_,
                    "name": name_future,
                    "nonNullName": None,
                    "nestedObject": object_future,
                    "friends": friends,
                }
            },
        )
        assert isinstance(result, ExperimentalIncrementalExecutionResults)

        assert result.initial_result.formatted == {
            "data": {"hero": {}},
            "pending": [
                {"id": "0", "path": ["hero"], "label": "R"},
                {"id": "1", "path": ["hero"], "label": "P1"},
                {"id": "2", "path": ["hero"], "label": "P2"},
            ],
            "hasNext": True,
        }

        iterator = result.subsequent_results

        assert (await anext(iterator)).formatted == {
            "completed": [
                {
                    "id": "0",
                    "errors": [
                        {
                            "message": "Cannot return null"
                            " for non-nullable field Hero.nonNullName.",
                            "locations": [{"line": 5, "column": 19}],
                            "path": ["hero", "nonNullName"],
                        },
                    ],
                },
            ],
            "hasNext": True,
        }

        name_future.set_result("Luke")

        assert (await anext(iterator)).formatted == {
            "pending": [{"id": "3", "path": ["hero"], "label": "C1"}],
            "incremental": [
                {"data": {"name": "Luke"}, "id": "1"},
                {"data": {"id": "1"}, "id": "3"},
            ],
            "completed": [{"id": "1"}, {"id": "3"}],
            "hasNext": True,
        }

        object_future.set_result({"name": "parent"})

        assert (await anext(iterator)).formatted == {
            "pending": [{"id": "4", "path": ["hero"], "label": "C2"}],
            "incremental": [
                {"data": {"nestedObject": {"name": "parent"}}, "id": "2"},
                {
                    "data": {
                        "friends": [
                            {"name": "Han"},
                            {"name": "Leia"},
                            {"name": "C-3PO"},
                        ]
                    },
                    "id": "4",
                },
            ],
            "completed": [{"id": "2"}, {"id": "4"}],
            "hasNext": False,
        }

        with pytest.raises(StopAsyncIteration):
            await anext(iterator)

        assert id_calls == 1

    async def handles_cancelling_child_deferred_fragments_if_parent_fragment_fails():
        """Handles cancelling child deferred fragments if parent fragment fails"""
        document = parse(
            """
            query {
              ... @defer {
                a {
                  someField
                  b {
                    c {
                      nonNullErrorField
                    }
                  }
                }
                ... @defer {
                  a {
                    someField
                  }
                }
              }
              a {
                ... @defer {
                  b {
                    c {
                      d
                    }
                  }
                }
              }
            }
            """
        )
        result = await complete(
            document,
            {"a": {"b": {"c": {"d": "d"}}, "someField": "someField"}},
        )
        assert result == [
            {
                "data": {"a": {}},
                "pending": [{"id": "0", "path": ["a"]}, {"id": "1", "path": []}],
                "hasNext": True,
            },
            {
                "incremental": [
                    {"data": {"b": {"c": {}}}, "id": "0"},
                    {"data": {"d": "d"}, "id": "0", "subPath": ["b", "c"]},
                ],
                "completed": [
                    {
                        "id": "1",
                        "errors": [
                            {
                                "message": "Cannot return null"
                                " for non-nullable field c.nonNullErrorField.",
                                "locations": [{"line": 8, "column": 23}],
                                "path": ["a", "b", "c", "nonNullErrorField"],
                            },
                        ],
                    },
                    {"id": "0"},
                ],
                "hasNext": False,
            },
        ]

    async def filters_a_payload_with_a_null_that_cannot_be_merged():
        """Filters a payload with a null that cannot be merged"""
        document = parse(
            """
            query {
              ... @defer {
                a {
                  someField
                  b {
                    c {
                      nonNullErrorField
                    }
                  }
                }
              }
              a {
                ... @defer {
                  b {
                    c {
                      d
                    }
                  }
                }
              }
            }
            """
        )

        result = await complete(
            document,
            {
                "a": {
                    "b": {"c": {"d": "d", "nonNullErrorField": Resolvers.slow_null}},
                    "someField": "someField",
                }
            },
            enable_early_execution=True,
        )

        assert result == [
            {
                "data": {"a": {}},
                "pending": [{"id": "0", "path": ["a"]}, {"id": "1", "path": []}],
                "hasNext": True,
            },
            {
                "incremental": [
                    {"data": {"b": {"c": {}}}, "id": "0"},
                    {"data": {"d": "d"}, "id": "0", "subPath": ["b", "c"]},
                ],
                "completed": [{"id": "0"}],
                "hasNext": True,
            },
            {
                "completed": [
                    {
                        "id": "1",
                        "errors": [
                            {
                                "message": "Cannot return null"
                                " for non-nullable field c.nonNullErrorField.",
                                "locations": [{"line": 8, "column": 23}],
                                "path": ["a", "b", "c", "nonNullErrorField"],
                            },
                        ],
                    },
                ],
                "hasNext": False,
            },
        ]

    async def cancels_deferred_fields_when_null_bubbling_cancels_the_defer():
        """Cancels deferred fields when initial result exhibits null bubbling

        Cancels deferred fields when initial result exhibits null bubbling,
        cancelling the defer.
        """
        document = parse(
            """
            query {
              hero {
                nonNullName
                ... @defer {
                  name
                }
              }
            }
            """
        )
        result = await complete(
            document,
            {"hero": {**hero, "nonNullName": lambda _info: None}},
            enable_early_execution=True,
        )

        assert result == {
            "data": {"hero": None},
            "errors": [
                {
                    "message": "Cannot return null"
                    " for non-nullable field Hero.nonNullName.",
                    "locations": [{"line": 4, "column": 17}],
                    "path": ["hero", "nonNullName"],
                },
            ],
        }

    async def cancels_deferred_fields_when_null_bubbling_cancels_new_fields():
        """Cancels deferred fields when initial result exhibits null bubbling

        Cancels deferred fields when initial result exhibits null bubbling,
        cancelling new fields.
        """
        document = parse(
            """
            query {
              hero {
                nonNullName
              }
              ... @defer {
                hero {
                  name
                }
              }
            }
            """
        )
        result = await complete(
            document,
            {"hero": {**hero, "nonNullName": lambda _info: None}},
            enable_early_execution=True,
        )

        assert result == {
            "data": {"hero": None},
            "errors": [
                {
                    "message": "Cannot return null"
                    " for non-nullable field Hero.nonNullName.",
                    "locations": [{"line": 4, "column": 17}],
                    "path": ["hero", "nonNullName"],
                },
            ],
        }

    async def keeps_deferred_work_outside_nulled_error_paths():
        """Keeps deferred work outside nulled error paths"""
        document = parse(
            """
            query {
              a {
                ... @defer {
                  someField
                }
                nonNullErrorField
              }
              g {
                ... @defer {
                  h
                }
              }
            }
            """
        )
        result = await complete(
            document,
            {
                "a": {"someField": "someField", "nonNullErrorField": None},
                "g": {"h": "value"},
            },
        )
        assert result == [
            {
                "data": {"a": None, "g": {}},
                "errors": [
                    {
                        "message": "Cannot return null"
                        " for non-nullable field a.nonNullErrorField.",
                        "locations": [{"line": 7, "column": 17}],
                        "path": ["a", "nonNullErrorField"],
                    },
                ],
                "pending": [{"id": "0", "path": ["g"]}],
                "hasNext": True,
            },
            {
                "incremental": [{"data": {"h": "value"}, "id": "0"}],
                "completed": [{"id": "0"}],
                "hasNext": False,
            },
        ]

    async def stops_late_initial_path_completion_before_deferred_response():
        """Stops late initial-path completion before publishing a deferred response"""
        document = parse(
            """
            query {
              hero {
                nonNullName
                nestedObject {
                  name
                }
              }
              g {
                ... @defer {
                  h
                }
              }
            }
            """
        )
        boom_future: Future[str] = Future()
        side_event = Event()
        late_value_calls = 0

        def late_value(_info):  # pragma: no cover
            nonlocal late_value_calls
            late_value_calls += 1
            return "late value"

        async def resolve_nested_object(_info):
            # never resumed: completion of the pending sibling is cancelled
            # when the non-null error bubbles up
            await side_event.wait()
            return {"name": late_value}  # pragma: no cover

        execute_result = experimental_execute_incrementally(
            schema,
            document,
            {
                "hero": {
                    "nonNullName": lambda _info: boom_future,
                    "nestedObject": resolve_nested_object,
                },
                "g": {"h": "value"},
            },
        )
        boom_future.set_exception(RuntimeError("boom"))
        assert is_awaitable(execute_result)
        result = await execute_result
        assert isinstance(result, ExperimentalIncrementalExecutionResults)

        result1 = result.initial_result
        assert result1.formatted == {
            "data": {"hero": None, "g": {}},
            "errors": [
                {
                    "message": "boom",
                    "locations": [{"line": 4, "column": 17}],
                    "path": ["hero", "nonNullName"],
                },
            ],
            "pending": [{"id": "0", "path": ["g"]}],
            "hasNext": True,
        }

        iterator = result.subsequent_results

        result2 = await anext(iterator)
        assert result2.formatted == {
            "incremental": [{"data": {"h": "value"}, "id": "0"}],
            "completed": [{"id": "0"}],
            "hasNext": False,
        }

        side_event.set()
        for _ in range(2):
            await sleep(0)
        assert late_value_calls == 0

        with pytest.raises(StopAsyncIteration):
            await anext(iterator)

    async def cancels_deferred_fields_when_deferred_result_exhibits_null_bubbling():
        """Cancels deferred fields when deferred result exhibits null bubbling"""
        document = parse(
            """
            query {
              ... @defer {
                hero {
                  nonNullName
                  name
                }
              }
            }
            """
        )
        result = await complete(
            document,
            {"hero": {**hero, "nonNullName": lambda _info: None}},
            enable_early_execution=True,
        )

        assert result == [
            {
                "data": {},
                "pending": [{"id": "0", "path": []}],
                "hasNext": True,
            },
            {
                "incremental": [
                    {
                        "data": {"hero": None},
                        "id": "0",
                        "errors": [
                            {
                                "message": "Cannot return null"
                                " for non-nullable field Hero.nonNullName.",
                                "locations": [{"line": 5, "column": 19}],
                                "path": ["hero", "nonNullName"],
                            },
                        ],
                    },
                ],
                "completed": [{"id": "0"}],
                "hasNext": False,
            },
        ]

    async def stops_late_deferred_payload_completion_after_null_bubbling():
        """Stops late deferred payload completion after deferred null bubbling"""
        document = parse(
            """
            query {
              ... @defer {
                hero {
                  nestedObject {
                    name
                  }
                  nonNullName
                }
              }
            }
            """
        )
        boom_future: Future[str] = Future()
        side_event = Event()
        late_value_calls = 0

        def late_value(_info):  # pragma: no cover
            nonlocal late_value_calls
            late_value_calls += 1
            return "late value"

        async def resolve_nested_object(_info):
            # never resumed: completion of the pending sibling is cancelled
            # when the non-null error bubbles up
            await side_event.wait()
            return {"name": late_value}  # pragma: no cover

        execute_result = experimental_execute_incrementally(
            schema,
            document,
            {
                "hero": {
                    "nestedObject": resolve_nested_object,
                    "nonNullName": lambda _info: boom_future,
                },
            },
            enable_early_execution=True,
        )
        boom_future.set_exception(RuntimeError("boom"))
        assert isinstance(execute_result, ExperimentalIncrementalExecutionResults)

        result1 = execute_result.initial_result
        assert result1.formatted == {
            "data": {},
            "pending": [{"id": "0", "path": []}],
            "hasNext": True,
        }

        iterator = execute_result.subsequent_results

        result2 = await anext(iterator)
        assert result2.formatted == {
            "incremental": [
                {
                    "data": {"hero": None},
                    "errors": [
                        {
                            "message": "boom",
                            "locations": [{"line": 8, "column": 19}],
                            "path": ["hero", "nonNullName"],
                        },
                    ],
                    "id": "0",
                },
            ],
            "completed": [{"id": "0"}],
            "hasNext": False,
        }

        side_event.set()
        for _ in range(2):
            await sleep(0)
        assert late_value_calls == 0

        with pytest.raises(StopAsyncIteration):
            await anext(iterator)

    async def deduplicates_list_fields():
        """Deduplicates list fields"""
        document = parse(
            """
            query {
              hero {
                friends {
                  name
                }
                ... @defer {
                  friends {
                    name
                  }
                }
              }
            }
            """
        )

        result = await complete(document)

        assert result == {
            "data": {
                "hero": {
                    "friends": [{"name": "Han"}, {"name": "Leia"}, {"name": "C-3PO"}]
                }
            },
        }

    async def deduplicates_async_iterable_list_fields():
        """Deduplicates async iterable list fields"""
        document = parse(
            """
            query {
              hero {
                friends {
                  name
                }
                ... @defer {
                  friends {
                    name
                  }
                }
              }
            }
            """
        )

        result = await complete(
            document, {"hero": {**hero, "friends": Resolvers.first_friend}}
        )

        assert result == {"data": {"hero": {"friends": [{"name": "Han"}]}}}

    async def deduplicates_empty_async_iterable_list_fields():
        """Deduplicates empty async iterable list fields"""
        document = parse(
            """
            query {
              hero {
                friends {
                  name
                }
                ... @defer {
                  friends {
                    name
                  }
                }
              }
            }
            """
        )

        async def resolve_friends(_info):
            await sleep(0)
            for friend in []:  # type: ignore
                yield friend  # pragma: no cover

        result = await complete(
            document, {"hero": {**hero, "friends": resolve_friends}}
        )

        assert result == {"data": {"hero": {"friends": []}}}

    async def does_not_deduplicate_list_fields_with_non_overlapping_fields():
        """Does not deduplicate list fields with non-overlapping fields"""
        document = parse(
            """
            query {
              hero {
                friends {
                  name
                }
                ... @defer {
                  friends {
                    id
                  }
                }
              }
            }
            """
        )
        result = await complete(document)

        assert result == [
            {
                "data": {
                    "hero": {
                        "friends": [
                            {"name": "Han"},
                            {"name": "Leia"},
                            {"name": "C-3PO"},
                        ]
                    }
                },
                "pending": [{"id": "0", "path": ["hero"]}],
                "hasNext": True,
            },
            {
                "incremental": [
                    {"data": {"id": "2"}, "id": "0", "subPath": ["friends", 0]},
                    {"data": {"id": "3"}, "id": "0", "subPath": ["friends", 1]},
                    {"data": {"id": "4"}, "id": "0", "subPath": ["friends", 2]},
                ],
                "completed": [{"id": "0"}],
                "hasNext": False,
            },
        ]

    async def deduplicates_list_fields_that_return_empty_lists():
        """Deduplicates list fields that return empty lists"""
        document = parse(
            """
            query {
              hero {
                friends {
                  name
                }
                ... @defer {
                  friends {
                    name
                  }
                }
              }
            }
            """
        )
        result = await complete(
            document, {"hero": {**hero, "friends": lambda _info: []}}
        )

        assert result == {"data": {"hero": {"friends": []}}}

    async def deduplicates_null_object_fields():
        """Deduplicates null object fields"""
        document = parse(
            """
            query {
              hero {
                nestedObject {
                  name
                }
                ... @defer {
                  nestedObject {
                    name
                  }
                }
              }
            }
            """
        )
        result = await complete(
            document, {"hero": {**hero, "nestedObject": lambda _info: None}}
        )

        assert result == {"data": {"hero": {"nestedObject": None}}}

    async def deduplicates_async_object_fields():
        """Deduplicates async object fields"""
        document = parse(
            """
            query {
              hero {
                nestedObject {
                  name
                }
                ... @defer {
                  nestedObject {
                    name
                  }
                }
              }
            }
            """
        )

        async def resolve_nested_object(_info):
            return {"name": "foo"}

        result = await complete(
            document, {"hero": {"nestedObject": resolve_nested_object}}
        )

        assert result == {"data": {"hero": {"nestedObject": {"name": "foo"}}}}

    async def handles_errors_thrown_in_deferred_fragments():
        """Handles errors thrown in deferred fragments"""
        document = parse(
            """
            query HeroNameQuery {
              hero {
                id
                ...NameFragment @defer
              }
            }
            fragment NameFragment on Hero {
              name
            }
            """
        )
        result = await complete(document, {"hero": {**hero, "name": Resolvers.bad}})

        assert result == [
            {
                "data": {"hero": {"id": "1"}},
                "pending": [{"id": "0", "path": ["hero"]}],
                "hasNext": True,
            },
            {
                "incremental": [
                    {
                        "data": {"name": None},
                        "id": "0",
                        "errors": [
                            {
                                "message": "bad",
                                "locations": [{"line": 9, "column": 15}],
                                "path": ["hero", "name"],
                            }
                        ],
                    },
                ],
                "completed": [{"id": "0"}],
                "hasNext": False,
            },
        ]

    async def handles_non_nullable_errors_thrown_in_deferred_fragments():
        """Handles non-nullable errors thrown in deferred fragments"""
        document = parse(
            """
            query HeroNameQuery {
              hero {
                id
                ...NameFragment @defer
              }
            }
            fragment NameFragment on Hero {
              nonNullName
            }
            """
        )
        result = await complete(
            document, {"hero": {**hero, "nonNullName": Resolvers.null}}
        )

        assert result == [
            {
                "data": {"hero": {"id": "1"}},
                "pending": [{"id": "0", "path": ["hero"]}],
                "hasNext": True,
            },
            {
                "completed": [
                    {
                        "id": "0",
                        "errors": [
                            {
                                "message": "Cannot return null for non-nullable field"
                                " Hero.nonNullName.",
                                "locations": [{"line": 9, "column": 15}],
                                "path": ["hero", "nonNullName"],
                            }
                        ],
                    },
                ],
                "hasNext": False,
            },
        ]

    async def handles_non_nullable_errors_thrown_outside_deferred_fragments():
        """Handles non-nullable errors thrown outside deferred fragments"""
        document = parse(
            """
            query HeroNameQuery {
              hero {
                nonNullName
                ...NameFragment @defer
              }
            }
            fragment NameFragment on Hero {
              id
            }
            """
        )
        result = await complete(
            document, {"hero": {**hero, "nonNullName": Resolvers.null}}
        )

        assert result == {
            "data": {"hero": None},
            "errors": [
                {
                    "message": "Cannot return null for non-nullable field"
                    " Hero.nonNullName.",
                    "locations": [{"line": 4, "column": 17}],
                    "path": ["hero", "nonNullName"],
                }
            ],
        }

    async def handles_async_non_nullable_errors_thrown_in_deferred_fragments():
        """Handles async non-nullable errors thrown in deferred fragments"""
        document = parse(
            """
            query HeroNameQuery {
              hero {
                id
                ...NameFragment @defer
              }
            }
            fragment NameFragment on Hero {
              nonNullName
            }
            """
        )
        result = await complete(
            document, {"hero": {**hero, "nonNullName": Resolvers.null_async}}
        )

        assert result == [
            {
                "data": {"hero": {"id": "1"}},
                "pending": [{"id": "0", "path": ["hero"]}],
                "hasNext": True,
            },
            {
                "completed": [
                    {
                        "id": "0",
                        "errors": [
                            {
                                "message": "Cannot return null for non-nullable field"
                                " Hero.nonNullName.",
                                "locations": [{"line": 9, "column": 15}],
                                "path": ["hero", "nonNullName"],
                            }
                        ],
                    },
                ],
                "hasNext": False,
            },
        ]

    async def returns_payloads_in_correct_order():
        """Returns payloads in correct order"""
        document = parse(
            """
            query HeroNameQuery {
              hero {
                id
                ...NameFragment @defer
              }
            }
            fragment NameFragment on Hero {
              name
              friends {
                ...NestedFragment @defer
              }
            }
            fragment NestedFragment on Friend {
              name
            }
            """
        )
        result = await complete(document, {"hero": {**hero, "name": Resolvers.slow}})

        assert result == [
            {
                "data": {"hero": {"id": "1"}},
                "pending": [{"id": "0", "path": ["hero"]}],
                "hasNext": True,
            },
            {
                "pending": [
                    {"id": "1", "path": ["hero", "friends", 0]},
                    {"id": "2", "path": ["hero", "friends", 1]},
                    {"id": "3", "path": ["hero", "friends", 2]},
                ],
                "incremental": [
                    {"data": {"name": "slow", "friends": [{}, {}, {}]}, "id": "0"},
                    {"data": {"name": "Han"}, "id": "1"},
                    {"data": {"name": "Leia"}, "id": "2"},
                    {"data": {"name": "C-3PO"}, "id": "3"},
                ],
                "completed": [{"id": "0"}, {"id": "1"}, {"id": "2"}, {"id": "3"}],
                "hasNext": False,
            },
        ]

    async def returns_payloads_from_synchronous_data_in_correct_order():
        """Returns payloads from synchronous data in correct order"""
        document = parse(
            """
            query HeroNameQuery {
              hero {
                id
                ...NameFragment @defer
              }
            }
            fragment NameFragment on Hero {
              name
              friends {
                ...NestedFragment @defer
              }
            }
            fragment NestedFragment on Friend {
              name
            }
            """
        )
        result = await complete(document)

        assert result == [
            {
                "data": {"hero": {"id": "1"}},
                "pending": [{"id": "0", "path": ["hero"]}],
                "hasNext": True,
            },
            {
                "pending": [
                    {"id": "1", "path": ["hero", "friends", 0]},
                    {"id": "2", "path": ["hero", "friends", 1]},
                    {"id": "3", "path": ["hero", "friends", 2]},
                ],
                "incremental": [
                    {"data": {"name": "Luke", "friends": [{}, {}, {}]}, "id": "0"},
                    {"data": {"name": "Han"}, "id": "1"},
                    {"data": {"name": "Leia"}, "id": "2"},
                    {"data": {"name": "C-3PO"}, "id": "3"},
                ],
                "completed": [{"id": "0"}, {"id": "1"}, {"id": "2"}, {"id": "3"}],
                "hasNext": False,
            },
        ]

    async def filters_deferred_payloads_when_list_item_from_async_iterable_nulled():
        """Filters deferred payloads when list item from async iterable is nulled

        Filters deferred payloads when a list item returned by an async iterable
        is nulled.
        """
        document = parse(
            """
            query {
              hero {
                friends {
                  nonNullName
                  ...NameFragment @defer
                }
              }
            }
            fragment NameFragment on Friend {
              name
            }
            """
        )

        result = await complete(
            document, {"hero": {**hero, "friends": Resolvers.first_friend}}
        )

        assert result == {
            "data": {"hero": {"friends": [None]}},
            "errors": [
                {
                    "message": "Cannot return null for non-nullable field"
                    " Friend.nonNullName.",
                    "locations": [{"line": 5, "column": 19}],
                    "path": ["hero", "friends", 0, "nonNullName"],
                }
            ],
        }

    async def original_execute_function_throws_error_if_deferred_and_all_is_sync():
        """Original execute function throws error if deferred and all is sync

        Original execute function throws error if anything is deferred and everything
        else is sync.
        """
        document = parse(
            """
            query Deferred {
              ... @defer { hero { id } }
            }
            """
        )

        with pytest.raises(GraphQLError) as exc_info:
            await execute(schema, document, {})  # type: ignore

        assert str(exc_info.value) == (
            "Executing this GraphQL operation would unexpectedly produce"
            " multiple payloads (due to @defer or @stream directive)"
        )

    async def original_execute_function_throws_error_if_deferred_and_not_all_is_sync():
        """Original execute function throws error if deferred and not all is sync

        Original execute function resolves to error if anything is deferred and
        something else is async.
        """
        document = parse(
            """
            query Deferred {
              hero { name }
              ... @defer { hero { id } }
            }
            """
        )

        root_value = {"hero": {**hero, "name": Resolvers.slow}}
        with pytest.raises(GraphQLError) as exc_info:
            await execute(schema, document, root_value)  # type: ignore

        assert str(exc_info.value) == (
            "Executing this GraphQL operation would unexpectedly produce"
            " multiple payloads (due to @defer or @stream directive)"
        )

    async def allows_deferred_execution_when_passed_abort_signal_if_not_aborted():
        """Should allow deferred execution when passed abortSignal, if not aborted"""
        abort_controller = AbortController()
        document = parse(
            """
            query {
              todo {
                id
                ... on Todo @defer {
                  author {
                    id
                  }
                }
              }
            }
            """
        )

        result = experimental_execute_incrementally(
            cancellation_schema,
            document,
            {"todo": {"author": {"id": "1"}}},
            abort_signal=abort_controller.signal,
        )
        assert isinstance(result, ExperimentalIncrementalExecutionResults)

        assert result.initial_result == {
            "data": {"todo": {"id": None}},
            "pending": [{"id": "0", "path": ["todo"]}],
            "hasNext": True,
        }

        iterator = result.subsequent_results
        payload1 = await anext(iterator)
        assert payload1 == {
            "incremental": [{"data": {"author": {"id": "1"}}, "id": "0"}],
            "completed": [{"id": "0"}],
            "hasNext": False,
        }

        with pytest.raises(StopAsyncIteration):
            await anext(iterator)

    async def stops_deferred_execution_when_aborted():
        """Should stop deferred execution when aborted"""
        abort_controller = AbortController()
        document = parse(
            """
            query {
              todo {
                id
                ... on Todo @defer {
                  author {
                    id
                  }
                }
              }
            }
            """
        )

        author_calls = 0

        def author(_info):
            nonlocal author_calls
            author_calls += 1  # pragma: no cover
            return {"id": "1"}  # pragma: no cover

        async def todo(_info):
            # never reached: the execution is aborted before the todo resolves
            return {"id": "1", "author": author}  # pragma: no cover

        awaitable_result = experimental_execute_incrementally(
            cancellation_schema,
            document,
            {"todo": todo},
            abort_signal=abort_controller.signal,
        )
        assert is_awaitable(awaitable_result)
        result_task = ensure_future(awaitable_result)

        abort_controller.abort()

        with pytest.raises(
            AbortedGraphQLExecutionError, match="This operation was aborted"
        ):
            await result_task
        assert author_calls == 0

    async def stops_deferred_execution_when_aborted_mid_execution():
        """Should stop deferred execution when aborted mid-execution"""
        abort_controller = AbortController()
        document = parse(
            """
            query {
              ... on Query @defer {
                todo {
                  id
                  author {
                    id
                  }
                }
              }
            }
            """
        )

        author_calls = 0

        async def author(_info):
            nonlocal author_calls
            author_calls += 1  # pragma: no cover
            return {"id": "1"}  # pragma: no cover

        async def todo(_info):
            # never reached: the execution is aborted before the todo resolves
            return {"id": "1", "author": author}  # pragma: no cover

        result = experimental_execute_incrementally(
            cancellation_schema,
            document,
            {"todo": todo},
            abort_signal=abort_controller.signal,
        )
        # the initial result has no non-deferred fields and completes early
        assert isinstance(result, ExperimentalIncrementalExecutionResults)

        abort_controller.abort()

        with pytest.raises(AbortError, match="This operation was aborted"):
            async for _patch in result.subsequent_results:
                pass  # pragma: no cover
        assert author_calls == 0

    async def reports_cancellation_on_the_next_pull_even_after_cleanup_has_finished():
        controller = AbortController()
        result = experimental_execute_incrementally(
            cancellation_schema,
            parse("{ ... @defer { scalarList } }"),
            abort_signal=controller.signal,
        )
        assert isinstance(result, ExperimentalIncrementalExecutionResults)
        controller.abort(RuntimeError("delivery cancelled"))
        await sleep(0)

        results = result.subsequent_results
        with pytest.raises(RuntimeError, match="delivery cancelled"):
            await anext(results)
        with pytest.raises(StopAsyncIteration):
            await anext(results)

    async def cancels_pending_deferred_execution_groups():
        """Cancels pending deferred execution groups"""
        abort_controller = AbortController()
        document = parse("{ scalarList ... @defer { slowScalarList } }")

        slow_future: Future[Any] = Future()

        result = experimental_execute_incrementally(
            cancellation_schema,
            document,
            {
                "scalarList": lambda _info: ["a"],
                "slowScalarList": lambda _info: slow_future,
            },
            enable_early_execution=True,
            abort_signal=abort_controller.signal,
        )
        assert isinstance(result, ExperimentalIncrementalExecutionResults)

        iterator = result.subsequent_results
        abort_controller.abort()

        with pytest.raises(AbortError, match="This operation was aborted"):
            await anext(iterator)

    async def cancels_pending_deferred_tasks_with_async_child_stream_cleanup():
        """Cancels pending deferred tasks with async child stream cleanup

        The operation rejects immediately with an aborted execution error that
        exposes the partial result; consuming the subsequent results of that
        partial result runs the async cleanup and rejects with the abort reason
        only after the cleanup has settled, so that no cleanup coroutine is left
        behind unawaited.
        """
        abort_controller = AbortController()
        document = parse(
            """
            query {
              todo {
                id
                ... @defer {
                  items @stream(initialCount: 0)
                  author {
                    id
                  }
                }
              }
              blocker
            }
            """
        )

        class ItemsSource:
            def __init__(self):
                self.aclose_started = Event()
                self.release_aclose = Event()
                self.aclose_calls = 0
                self.aclose_finished = False

            def __aiter__(self):
                return self

            async def __anext__(self):
                await Future()  # never resolves
                raise StopAsyncIteration  # pragma: no cover

            async def aclose(self):
                self.aclose_calls += 1
                self.aclose_started.set()
                await self.release_aclose.wait()
                self.aclose_finished = True

        items_source = ItemsSource()
        blocker_started = Event()
        items_started = Event()
        author_started = Event()

        async def blocker(_info):
            blocker_started.set()
            await Future()  # never resolves

        def items(_info):
            items_started.set()
            return items_source

        async def author(_info):
            author_started.set()
            await Future()  # never resolves

        result_task = ensure_future(
            experimental_execute_incrementally(  # type: ignore
                cancellation_schema,
                document,
                {
                    "blocker": blocker,
                    "todo": {"id": "todo", "items": items, "author": author},
                },
                abort_signal=abort_controller.signal,
                enable_early_execution=True,
            )
        )

        await blocker_started.wait()
        await items_started.wait()
        await author_started.wait()

        abort_controller.abort()
        with pytest.raises(
            AbortedGraphQLExecutionError, match="This operation was aborted"
        ) as exc_info:
            await result_task

        # the cleanup runs even if the exposed partial result is not consumed
        await items_source.aclose_started.wait()
        assert items_source.aclose_calls == 1
        items_source.release_aclose.set()
        result = await exc_info.value.aborted_result
        assert isinstance(result, ExperimentalIncrementalExecutionResults)
        while not items_source.aclose_finished:  # noqa: ASYNC110
            await sleep(0)

    async def ignores_deferred_payloads_resolved_after_cancellation():
        """Should ignore deferred payloads resolved after cancellation"""
        abort_controller = AbortController()
        document = parse(
            """
            query {
              todo {
                id
                ... @defer {
                  author {
                    id
                  }
                }
              }
            }
            """
        )

        author_started = Event()
        author_future: Future[Any] = Future()

        def author(_info):
            author_started.set()
            return author_future

        result = experimental_execute_incrementally(
            cancellation_schema,
            document,
            {"todo": {"id": "todo", "author": author}},
            abort_signal=abort_controller.signal,
            enable_early_execution=True,
        )
        assert isinstance(result, ExperimentalIncrementalExecutionResults)

        iterator = result.subsequent_results
        next_task = ensure_future(anext(iterator))

        await author_started.wait()
        abort_controller.abort()

        author_future.set_result({"id": "author"})  # the late result is ignored

        with pytest.raises(AbortError, match="This operation was aborted"):
            await next_task

    async def ignores_deferred_errors_after_cancellation():
        """Should ignore deferred errors after cancellation"""
        abort_controller = AbortController()
        document = parse(
            """
            query {
              todo {
                id
                ... @defer {
                  author {
                    id
                  }
                }
              }
            }
            """
        )

        author_started = Event()
        author_future: Future[Any] = Future()

        def author(_info):
            author_started.set()
            return author_future

        result = experimental_execute_incrementally(
            cancellation_schema,
            document,
            {"todo": {"id": "todo", "author": author}},
            abort_signal=abort_controller.signal,
            enable_early_execution=True,
        )
        assert isinstance(result, ExperimentalIncrementalExecutionResults)

        iterator = result.subsequent_results
        next_task = ensure_future(anext(iterator))

        await author_started.wait()
        abort_controller.abort()

        # the late error is ignored and absorbed instead of being reported
        author_future.set_exception(RuntimeError("late error"))

        with pytest.raises(AbortError, match="This operation was aborted"):
            await next_task


def describe_defer_directive_with_errors_and_nested_defer():
    """Regression tests for graphql-python/graphql-core#271."""

    async def does_not_reach_invalid_state_when_sibling_fragments_error():
        """Sibling erroring ``@defer`` fragments with nested ``@defer`` must not crash.

        Two sibling top-level ``@defer`` fragments that each resolve a distinct
        erroring field and each contain a nested ``@defer`` used to crash the
        incremental graph with "Invalid state while adding deferred fragment
        node": a failing
        execution group removes its parentless (root) deferred fragment, and a
        sibling execution group completing afterwards then recursed up into the
        removed record and hit the invariant. See issue #271.
        """

        async def resolve_fast(_source, _info) -> str:
            await sleep(0)
            return "fast"

        def resolve_error(_source, _info) -> str:
            raise RuntimeError("bad")

        async def resolve_obj(_source, _info) -> dict:
            await sleep(0)
            return {}

        obj_type: GraphQLObjectType = GraphQLObjectType(
            "Obj",
            lambda: {
                "fast": GraphQLField(GraphQLString, resolve=resolve_fast),
                "boom": GraphQLField(GraphQLString, resolve=resolve_error),
                "boomNonNull": GraphQLField(
                    GraphQLNonNull(GraphQLString), resolve=resolve_error
                ),
                "child": GraphQLField(obj_type, resolve=resolve_obj),
            },
        )
        local_schema = GraphQLSchema(
            GraphQLObjectType(
                "Query", {"obj": GraphQLField(obj_type, resolve=resolve_obj)}
            )
        )
        # The two siblings must error on DISTINCT fields (`boom` vs `boomNonNull`):
        # erroring on the same field in both does not reproduce the crash. The
        # nested `@defer` selections may be identical.
        document = parse(
            """
            query {
              obj {
                ... @defer(label: "a") {
                  boom
                  child { ... @defer(label: "b") { fast } }
                }
                ... @defer(label: "c") {
                  boomNonNull
                  child { ... @defer(label: "d") { fast } }
                }
              }
            }
            """
        )

        for early_execution in (False, True):
            result = experimental_execute_incrementally(
                local_schema, document, {}, enable_early_execution=early_execution
            )
            assert is_awaitable(result)
            result = await result
            assert isinstance(result, ExperimentalIncrementalExecutionResults)
            initial = result.initial_result.formatted
            # Draining the stream must not raise
            # "Invalid state while adding deferred fragment node".
            subsequent = [patch.formatted async for patch in result.subsequent_results]
            payloads: list[Any] = [initial, *subsequent]

            # The stream must terminate cleanly: `hasNext` is true on every
            # payload except the last, which ends the stream.
            assert initial["hasNext"] is True
            assert subsequent[-1]["hasNext"] is False
            assert all(patch["hasNext"] is True for patch in subsequent[:-1])

            # The two sibling fragments are announced up front on the empty obj.
            assert initial["data"] == {"obj": {}}

            # Aggregate announcements, deliveries and completions across the
            # whole stream; their grouping into payloads is not asserted as it
            # depends on resolver scheduling and `enable_early_execution`.
            pending = [p for payload in payloads for p in payload.get("pending", [])]
            incremental = [
                i for payload in payloads for i in payload.get("incremental", [])
            ]
            completed = [
                c for payload in payloads for c in payload.get("completed", [])
            ]
            label_of_id = {p["id"]: p["label"] for p in pending}

            # The nested `@defer` under the errored fragment (`d`) must never be
            # announced or delivered; only `a`, `c` and the good nested `b` are.
            assert {p["label"] for p in pending} == {"a", "b", "c"}

            # The non-null sibling (`c`) fails with the resolver error on its
            # own field, removing that whole fragment.
            (c_id,) = [id_ for id_, label in label_of_id.items() if label == "c"]
            c_completed = [c for c in completed if c["id"] == c_id]
            assert len(c_completed) == 1
            c_errors = c_completed[0].get("errors")
            assert c_errors is not None
            assert c_errors[0]["message"] == "bad"
            assert c_errors[0]["path"] == ["obj", "boomNonNull"]

            # The nullable sibling (`a`) survives: `boom` is delivered as null
            # with a field error, and the fragment completes without an error.
            (a_id,) = [id_ for id_, label in label_of_id.items() if label == "a"]
            assert {"id": a_id} in completed
            boom_entries = [i for i in incremental if i.get("data") == {"boom": None}]
            assert boom_entries
            assert all(e["errors"][0]["path"] == ["obj", "boom"] for e in boom_entries)

            # The good nested defer `b` is delivered exactly once; because `d`
            # is dropped, `fast` appears only once across the whole stream.
            (b_id,) = [id_ for id_, label in label_of_id.items() if label == "b"]
            fast_entries = [i for i in incremental if i.get("data") == {"fast": "fast"}]
            assert fast_entries == [{"data": {"fast": "fast"}, "id": b_id}]


def describe_defer_and_stream_on_spec_invalid_queries():
    """Regression tests for graphql-python/graphql-core#272."""

    @pytest.mark.timeout(1)
    @pytest.mark.parametrize("early_execution", [False, True])
    async def terminates_when_streamed_field_conflicts_with_deferred_selection(
        early_execution,
    ):
        """A spec-invalid ``@defer``/``@stream`` combination must not hang.

        A streamed list field without a subselection that also merge-conflicts
        with an unstreamed selection of the same field inside a sibling
        ``@defer`` used to deadlock incremental delivery whenever another field
        of that sibling resolved later than the streamed field: the incremental
        graph never converged to a terminal state, so ``subsequent_results``
        never yielded a final payload with ``hasNext: False``. Spec-valid
        queries were not affected, but ``experimental_execute_incrementally``
        may be called without a prior validation pass and must terminate on
        invalid input, too. See issue #272.
        """

        async def resolve_fast(_source, _info) -> str:
            # `fast` must resolve (at least) two event loop iterations later
            # than `child` and `items` to trigger the deadlock
            await sleep(0)
            await sleep(0)
            return "fast"

        async def resolve_obj(_source, _info) -> dict:
            return {}

        async def resolve_list(_source, _info) -> list:
            return [{}, {}]

        obj_type: GraphQLObjectType = GraphQLObjectType(
            "Obj",
            lambda: {
                "fast": GraphQLField(GraphQLString, resolve=resolve_fast),
                "child": GraphQLField(obj_type, resolve=resolve_obj),
                "items": GraphQLField(GraphQLList(obj_type), resolve=resolve_list),
            },
        )
        local_schema = GraphQLSchema(
            GraphQLObjectType(
                "Query", {"obj": GraphQLField(obj_type, resolve=resolve_obj)}
            )
        )
        # The query is spec-invalid in two ways: the streamed `items` field
        # lacks a subselection, and it merge-conflicts with the unstreamed
        # `items` selection inside the sibling `@defer`. Neither invalid
        # feature alone triggered the deadlock, and fixing either (aliasing
        # the conflict away or adding a subselection) made it disappear.
        document = parse(
            """
            query {
              obj {
                ... {
                  child {
                    child {
                      ... @defer(label: "L4") { items @stream(initialCount: 1) }
                    }
                    ... @defer { child { fast items } }
                  }
                }
              }
            }
            """
        )

        result = experimental_execute_incrementally(
            local_schema, document, {}, enable_early_execution=early_execution
        )
        assert is_awaitable(result)
        result = await result
        assert isinstance(result, ExperimentalIncrementalExecutionResults)
        initial = result.initial_result.formatted
        # Draining the stream must terminate (guarded by the timeout above).
        subsequent = [patch.formatted async for patch in result.subsequent_results]
        payloads: list[Any] = [initial, *subsequent]

        # The stream must terminate cleanly: `hasNext` is true on every
        # payload except the last, which ends the stream.
        assert initial["hasNext"] is True
        assert subsequent[-1]["hasNext"] is False
        assert all(patch["hasNext"] is True for patch in subsequent[:-1])

        assert initial["data"] == {"obj": {"child": {"child": {}}}}

        # Aggregate announcements, deliveries and completions across the
        # whole stream; their grouping into payloads is not asserted as it
        # depends on resolver scheduling and `enable_early_execution`.
        pending = [p for payload in payloads for p in payload.get("pending", [])]
        incremental = [
            i for payload in payloads for i in payload.get("incremental", [])
        ]
        completed = [c for payload in payloads for c in payload.get("completed", [])]

        # Three delivery groups are announced: the anonymous `@defer`, the
        # labeled nested `@defer`, and the stream over `items`.
        id_of_path = {tuple(p["path"]): p["id"] for p in pending}
        label_of_path = {tuple(p["path"]): p.get("label") for p in pending}
        assert label_of_path == {
            ("obj", "child"): None,
            ("obj", "child", "child"): "L4",
            ("obj", "child", "child", "items"): None,
        }

        # Every announced group completes exactly once and without errors.
        assert sorted(c["id"] for c in completed) == sorted(id_of_path.values())
        assert all("errors" not in c for c in completed)

        # All three groups deliver: the initial streamed item under `L4` and
        # the second item via the stream (both as empty objects, since the
        # invalid selection has no subfields), and `fast` exactly once under
        # the anonymous `@defer` (the conflicting unstreamed `items` selection
        # merges into the streamed one instead of being delivered again).
        expected_deliveries = [
            {"data": {"items": [{}]}, "id": id_of_path["obj", "child", "child"]},
            {"items": [{}], "id": id_of_path["obj", "child", "child", "items"]},
            {
                "data": {"fast": "fast"},
                "id": id_of_path["obj", "child"],
                "subPath": ["child"],
            },
        ]
        assert len(incremental) == len(expected_deliveries)
        for entry in expected_deliveries:
            assert entry in incremental
