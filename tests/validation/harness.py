from __future__ import annotations

from typing import TYPE_CHECKING, Any

from graphql.language import parse
from graphql.utilities import build_schema
from graphql.validation import ASTValidationContext, ASTValidationRule
from graphql.validation.validate import validate, validate_sdl
from graphql.validation.validation_context import MAX_FRAGMENT_WORK

if TYPE_CHECKING:
    from graphql.error import GraphQLError
    from graphql.type import GraphQLSchema

__all__ = [
    "assert_sdl_validation_errors",
    "assert_validation_errors",
    "test_schema",
    "with_remaining_fragment_work",
]

test_schema = build_schema(
    """
    interface Mammal {
      mother: Mammal
      father: Mammal
    }

    interface Pet {
      name(surname: Boolean): String
    }

    interface Canine implements Mammal {
      name(surname: Boolean): String
      mother: Canine
      father: Canine
    }

    enum DogCommand {
      SIT
      HEEL
      DOWN
    }

    scalar GeoPoint

    type Dog implements Pet & Mammal & Canine {
      name(surname: Boolean): String
      nickname: String
      barkVolume: Int
      barks: Boolean
      doesKnowCommand(dogCommand: DogCommand): Boolean
      isHouseTrained(atOtherHomes: Boolean = true): Boolean
      isAtLocation(x: Int, y: Int): Boolean
      distanceFrom(loc: GeoPoint): Float
      mother: Dog
      father: Dog
    }

    type Cat implements Pet {
      name(surname: Boolean): String
      nickname: String
      meows: Boolean
      meowsVolume: Int
      furColor: FurColor
    }

    union CatOrDog = Cat | Dog

    type Human {
      name(surname: Boolean): String
      pets: [Pet]
      relatives: [Human]!
    }

    enum FurColor {
      BROWN
      BLACK
      TAN
      SPOTTED
      NO_FUR
      UNKNOWN
    }

    input ComplexInput {
      requiredField: Boolean!
      nonNullField: Boolean! = false
      intField: Int
      stringField: String
      booleanField: Boolean
      stringListField: [String]
    }

    input OneOfInput @oneOf {
      stringField: String
      intField: Int
    }

    type ComplicatedArgs {
      # TODO List
      # TODO Coercion
      # TODO NotNulls
      intArgField(intArg: Int): String
      nonNullIntArgField(nonNullIntArg: Int!): String
      stringArgField(stringArg: String): String
      booleanArgField(booleanArg: Boolean): String
      enumArgField(enumArg: FurColor): String
      floatArgField(floatArg: Float): String
      idArgField(idArg: ID): String
      stringListArgField(stringListArg: [String]): String
      stringListNonNullArgField(stringListNonNullArg: [String!]): String
      complexArgField(complexArg: ComplexInput): String
      oneOfArgField(oneOfArg: OneOfInput): String
      nonNullOneOfArgField(nonNullOneOfArg: OneOfInput!): String
      oneOfListArgField(oneOfListArg: [OneOfInput]): String
      oneOfListNonNullArgField(oneOfListNonNullArg: [OneOfInput!]): String
      multipleReqs(req1: Int!, req2: Int!): String
      nonNullFieldWithDefault(arg: Int! = 0): String
      multipleOpts(opt1: Int = 0, opt2: Int = 0): String
      multipleOptAndReq(req1: Int!, req2: Int!, opt1: Int = 0, opt2: Int = 0): String
    }

    type QueryRoot {
      human(id: ID): Human
      dog: Dog
      cat: Cat
      pet: Pet
      catOrDog: CatOrDog
      complicatedArgs: ComplicatedArgs
    }

    schema {
      query: QueryRoot
    }

    directive @onField on FIELD
    """
)


def with_remaining_fragment_work(units: int) -> type[ASTValidationRule]:
    """Get a rule that leaves only the given units of the fragment work budget."""

    class SpendingRule(ASTValidationRule):
        def __init__(self, context: ASTValidationContext) -> None:
            super().__init__(context)
            items = range(MAX_FRAGMENT_WORK - units)
            # The first scan is free.
            context.spend_fragment_work(items)
            context.spend_fragment_work(items)

    return SpendingRule


def assert_validation_errors(
    rule: type[ASTValidationRule],
    query_str: str,
    errors: list[GraphQLError | dict[str, Any]],
    schema: GraphQLSchema = test_schema,
    hide_suggestions: bool = False,
) -> list[GraphQLError]:
    doc = parse(query_str, experimental_fragment_arguments=True)
    returned_errors = validate(schema, doc, [rule], hide_suggestions=hide_suggestions)
    assert returned_errors == errors
    return returned_errors


def assert_sdl_validation_errors(
    rule: type[ASTValidationRule],
    sdl_str: str,
    errors: list[GraphQLError | dict[str, Any]],
    schema: GraphQLSchema | None = None,
    hide_suggestions: bool = False,
) -> list[GraphQLError]:
    doc = parse(sdl_str)
    returned_errors = validate_sdl(doc, schema, [rule], hide_suggestions)
    assert returned_errors == errors
    return returned_errors
