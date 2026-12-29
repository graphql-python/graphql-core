"""Validation context"""

from __future__ import annotations

from typing import (
    TYPE_CHECKING,
    Any,
    NamedTuple,
    cast,
)

from ..language import (
    DocumentNode,
    FragmentDefinitionNode,
    FragmentSpreadNode,
    ObjectFieldNode,
    OperationDefinitionNode,
    SelectionSetNode,
    VariableDefinitionNode,
    VariableNode,
    Visitor,
    VisitorAction,
    visit,
)
from ..pyutils import RefMap, RefSet, SuggestionBudget
from ..utilities import TypeInfo, TypeInfoVisitor

if TYPE_CHECKING:
    from collections.abc import Callable, Collection

    from ..error import GraphQLError
    from ..type import (
        GraphQLArgument,
        GraphQLCompositeType,
        GraphQLDirective,
        GraphQLEnumValue,
        GraphQLField,
        GraphQLInputType,
        GraphQLOutputType,
        GraphQLSchema,
    )
    from ..utilities.type_info import FragmentSignature, FragmentSignatureByNameFn
    from .get_fragment_graph import FragmentGraph

from typing import TypeAlias

__all__ = [
    "MAX_FRAGMENT_REUSE_WORK",
    "MAX_FRAGMENT_WORK",
    "ASTValidationContext",
    "SDLValidationContext",
    "ValidationContext",
    "VariableUsage",
    "VariableUsageVisitor",
]

NodeWithSelectionSet: TypeAlias = OperationDefinitionNode | FragmentDefinitionNode

# The maximum amount of work spent on repeated scans of the fragments shared by the
# operations of a single document, counted in the scanned items, such as fragment
# spreads and variable usages. Once it is exhausted, validation is aborted with a
# "Validation aborted." error. Unlike GraphQL.js, the budget can be raised or lowered
# by assigning to ``graphql.validation.validation_context.MAX_FRAGMENT_WORK``.
MAX_FRAGMENT_WORK = 50_000

# The default for the maximum amount of work from reusing named fragments in a single
# operation, see the ``MaxFragmentReuseRule``. It is used when validation is started
# without the ``max_fragment_reuse_work`` option. Unlike GraphQL.js, the default can be
# raised or lowered by assigning to
# ``graphql.validation.validation_context.MAX_FRAGMENT_REUSE_WORK``, which also works
# when validation is started by a framework that does not support the option. The limit
# can be disabled by assigning ``math.inf``.
MAX_FRAGMENT_REUSE_WORK: float = 50_000


class VariableUsage(NamedTuple):
    """Variable usage"""

    node: VariableNode
    type: GraphQLInputType | None
    parent_type: GraphQLInputType | None
    is_object_field: bool
    default_value: Any
    fragment_variable_definition: VariableDefinitionNode | None


class VariableUsageVisitor(Visitor):
    """Visitor adding all variable usages to a given list."""

    usages: list[VariableUsage]

    def __init__(
        self,
        type_info: TypeInfo,
        fragment_definition: FragmentDefinitionNode | None = None,
    ) -> None:
        super().__init__()
        self.usages = []
        self._append_usage = self.usages.append
        self._type_info = type_info
        self._fragment_definition = fragment_definition
        self._is_object_field = False

    def enter_variable_definition(self, *_args: Any) -> VisitorAction:
        return self.SKIP

    def enter_object_field(self, node: ObjectFieldNode, *_args: Any) -> None:
        self._is_object_field = isinstance(node.value, VariableNode)

    def enter_variable(self, node: VariableNode, *_args: Any) -> VisitorAction:
        type_info = self._type_info
        fragment_definition = self._fragment_definition
        fragment_variable_definition = None
        if fragment_definition:
            fragment_signature = type_info.get_fragment_signature_by_name()(
                fragment_definition.name.value
            )
            if fragment_signature:
                fragment_variable_definition = (
                    fragment_signature.variable_definitions.get(node.name.value)
                )
        self._append_usage(
            VariableUsage(
                node,
                type_info.get_input_type(),
                type_info.get_parent_input_type(),
                self._is_object_field,
                type_info.get_default_value(),
                fragment_variable_definition,
            )
        )
        self._is_object_field = False
        return None


class ASTValidationContext:
    """Utility class providing a context for validation of an AST.

    An instance of this class is passed as the context attribute to all Validators,
    allowing access to commonly useful contextual information from within a validation
    rule.

    :param ast: Document AST being validated.
    :param on_error: Callback invoked for each validation error.

    >>> from graphql import GraphQLError, parse
    >>> from graphql.validation import ASTValidationContext
    >>> errors = []
    >>> context = ASTValidationContext(parse('{ greeting }'), errors.append)
    >>> context.document.kind
    'document'
    >>> context.report_error(GraphQLError('Example validation error.'))
    >>> errors[0].message
    'Example validation error.'
    """

    document: DocumentNode
    """The document AST being validated."""

    # This budget is shared across operations, because the whole document is checked.
    _remaining_fragment_work: int
    _visited_fragment_collections: RefSet[Collection[Any]]
    _suggestion_budget: SuggestionBudget
    _fragments: dict[str, FragmentDefinitionNode] | None
    _fragment_graph: FragmentGraph | None
    _fragment_spreads: RefMap[SelectionSetNode, list[FragmentSpreadNode]]
    _direct_fragment_names: RefMap[list[FragmentSpreadNode], list[str]]
    _recursively_referenced_fragments: dict[
        frozenset[str], list[FragmentDefinitionNode]
    ]

    def __init__(
        self, ast: DocumentNode, on_error: Callable[[GraphQLError], None]
    ) -> None:
        self._remaining_fragment_work = MAX_FRAGMENT_WORK
        self._visited_fragment_collections = RefSet()
        self._suggestion_budget = SuggestionBudget()
        self.document = ast
        self.on_error = on_error  # type: ignore
        self._fragments = None
        self._fragment_graph = None
        self._fragment_spreads = RefMap()
        self._direct_fragment_names = RefMap()
        self._recursively_referenced_fragments = {}

    @property
    def suggestion_budget(self) -> SuggestionBudget:
        """Shared work allowance for computing error suggestions.

        :meta private:
        """
        return self._suggestion_budget

    def on_error(self, error: GraphQLError) -> None:
        """Handle a validation error.

        This method is replaced with the ``on_error`` callback passed to the
        constructor.

        :param error: The validation error.

        >>> from graphql import GraphQLError, parse
        >>> from graphql.validation import ASTValidationContext
        >>> context = ASTValidationContext(parse('{ greeting }'), print)
        >>> context.on_error(GraphQLError('Example validation error.'))
        Example validation error.
        """

    def report_error(self, error: GraphQLError) -> None:
        """Report a validation error.

        :param error: The validation error to report.

        >>> from graphql import GraphQLError, parse
        >>> from graphql.validation import ASTValidationContext
        >>> errors = []
        >>> context = ASTValidationContext(parse('{ greeting }'), errors.append)
        >>> context.report_error(GraphQLError('Example validation error.'))
        >>> errors[0].message
        'Example validation error.'
        """
        self.on_error(error)

    def get_fragment(self, name: str) -> FragmentDefinitionNode | None:
        """Get the fragment definition with the given name from the document.

        :param name: The name of the fragment.
        :returns: The fragment definition, or ``None`` if there is no such fragment.

        >>> from graphql import parse
        >>> from graphql.validation import ASTValidationContext
        >>> document = parse('{ ...Greeting } fragment Greeting on Query { greeting }')
        >>> context = ASTValidationContext(document, print)
        >>> context.get_fragment('Greeting').type_condition.name.value
        'Query'
        >>> context.get_fragment('Missing') is None
        True
        """
        fragments = self._fragments
        if fragments is None:
            fragments = {
                statement.name.value: statement
                for statement in self.document.definitions
                if isinstance(statement, FragmentDefinitionNode)
            }

            self._fragments = fragments
        return fragments.get(name)

    def get_fragment_spreads(self, node: SelectionSetNode) -> list[FragmentSpreadNode]:
        """Get all fragment spreads contained in the given selection set.

        This includes fragment spreads in nested selection sets, but not the ones
        inside the spread fragments themselves.

        :param node: The selection set node to inspect.
        :returns: The fragment spreads found in the selection set.

        >>> from graphql import parse
        >>> from graphql.validation import ASTValidationContext
        >>> document = parse('{ ...A viewer { ...B } }')
        >>> context = ASTValidationContext(document, print)
        >>> selection_set = document.definitions[0].selection_set
        >>> spreads = context.get_fragment_spreads(selection_set)
        >>> [spread.name.value for spread in spreads]
        ['A', 'B']
        """
        spreads = self._fragment_spreads.get(node)
        if spreads is None:
            spreads = []
            append_spread = spreads.append
            sets_to_visit = [node]
            append_set = sets_to_visit.append
            pop_set = sets_to_visit.pop
            while sets_to_visit:
                visited_set = pop_set()
                for selection in visited_set.selections:
                    if isinstance(selection, FragmentSpreadNode):
                        append_spread(selection)
                    else:
                        set_to_visit = cast(
                            "NodeWithSelectionSet", selection
                        ).selection_set
                        if set_to_visit:
                            append_set(set_to_visit)
            self._fragment_spreads[node] = spreads
        return spreads

    # TODO: In the next major version, accept multiple operations here and
    # remove get_recursively_referenced_fragments_for_operations.
    def get_recursively_referenced_fragments(
        self, operation: OperationDefinitionNode
    ) -> list[FragmentDefinitionNode]:
        """Get all fragments referenced by the operation, directly or indirectly.

        :param operation: The operation definition to inspect.
        :returns: The fragment definitions reachable from the operation.

        >>> from graphql import parse
        >>> from graphql.validation import ASTValidationContext
        >>> document = parse('''
        ...     { ...A }
        ...     fragment A on Query { ...B }
        ...     fragment B on Query { greeting }
        ... ''')
        >>> context = ASTValidationContext(document, print)
        >>> operation = document.definitions[0]
        >>> fragments = context.get_recursively_referenced_fragments(operation)
        >>> [fragment.name.value for fragment in fragments]
        ['A', 'B']
        """
        spreads = self.get_fragment_spreads(operation.selection_set)
        return self._get_referenced_fragments(self._get_direct_fragment_names(spreads))

    def get_recursively_referenced_fragments_for_operations(
        self, operations: Collection[OperationDefinitionNode] | None = None
    ) -> list[FragmentDefinitionNode]:
        """Get all fragments referenced by the operations, directly or indirectly.

        :param operations: The operation definitions to inspect. Defaults to all
            operations in the document.
        :returns: The fragment definitions reachable from any of the operations.

        >>> from graphql import parse
        >>> from graphql.validation import ASTValidationContext
        >>> document = parse('''
        ...     query One { ...A }
        ...     query Two { ...B }
        ...     fragment A on Query { greeting }
        ...     fragment B on Query { farewell }
        ...     fragment C on Query { greeting }
        ... ''')
        >>> context = ASTValidationContext(document, print)
        >>> operations = document.definitions[:2]
        >>> fragments = context.get_recursively_referenced_fragments_for_operations(
        ...     operations)
        >>> sorted(fragment.name.value for fragment in fragments)
        ['A', 'B']
        """
        definitions = self.document.definitions if operations is None else operations
        # Use a dictionary to keep the names in the order in which they are spread.
        fragment_names: dict[str, None] = {}
        for node in definitions:
            if isinstance(node, OperationDefinitionNode):
                spreads = self.get_fragment_spreads(node.selection_set)
                fragment_names.update(
                    dict.fromkeys(self._get_direct_fragment_names(spreads))
                )
        # The whole document needs only one walk. Selected operations can revisit
        # the same fragments in different groups.
        return self._get_referenced_fragments(
            fragment_names, spend_work=operations is not None
        )

    def spend_fragment_work(self, items: Collection[Any]) -> None:
        """Spend work on shared fragments and abort validation when exhausted.

        The first scan of each collection is free across the document. Every further
        scan of the same collection costs the number of its items.

        :param items: The collection that is going to be scanned.
        :raises ValidationAbortedError: If the budget for fragment work is exhausted.

        :meta private:
        """
        if not items:
            return
        visited = self._visited_fragment_collections
        if items not in visited:
            visited.add(items)
            return
        self._remaining_fragment_work -= len(items)
        if self._remaining_fragment_work < 0:
            from .validate import ValidationAbortedError

            msg = "Validation aborted."
            raise ValidationAbortedError(msg)

    def _get_direct_fragment_names(
        self, spreads: list[FragmentSpreadNode]
    ) -> list[str]:
        """Get the distinct names in the given list of fragment spreads.

        Reachability only depends on distinct names. The check for unused fragments and
        operations that share fragments can reuse them.
        """
        names = self._direct_fragment_names.get(spreads)
        if names is None:
            names = list(dict.fromkeys(spread.name.value for spread in spreads))
            self._direct_fragment_names[spreads] = names
        return names

    def _get_referenced_fragments(
        self, fragment_names: Collection[str], spend_work: bool = True
    ) -> list[FragmentDefinitionNode]:
        """Get all fragments that can be reached from the given fragment names."""
        key = frozenset(fragment_names)
        fragments = self._recursively_referenced_fragments.get(key)
        if fragments is None:
            fragments = []
            collected_names = set(key)
            # the list grows while it is iterated, like a set in JavaScript
            names_to_visit = list(fragment_names)
            for name in names_to_visit:
                fragment = self.get_fragment(name)
                if not fragment:
                    continue
                fragments.append(fragment)
                spreads = self.get_fragment_spreads(fragment.selection_set)
                direct_names = self._get_direct_fragment_names(spreads)
                if spend_work:
                    self.spend_fragment_work(direct_names)
                for direct_name in direct_names:
                    if direct_name not in collected_names:
                        collected_names.add(direct_name)
                        names_to_visit.append(direct_name)
            self._recursively_referenced_fragments[key] = fragments
        return fragments


class SDLValidationContext(ASTValidationContext):
    """Utility class providing a context for validation of an SDL AST.

    An instance of this class is passed as the context attribute to all Validators,
    allowing access to commonly useful contextual information from within a validation
    rule.

    :param ast: SDL document AST being validated.
    :param schema: Schema being extended, if any.
    :param on_error: Callback invoked for each validation error.
    :param hide_suggestions: Whether suggestion text should be omitted from errors.

    >>> from graphql import build_schema, parse
    >>> from graphql.validation import SDLValidationContext
    >>> schema = build_schema('type Query { greeting: String }')
    >>> document = parse('extend type Query { farewell: String }')
    >>> context = SDLValidationContext(document, schema, print)
    >>> context.schema is schema
    True
    >>> SDLValidationContext(document, None, print).schema is None
    True
    """

    schema: GraphQLSchema | None
    """The schema being extended, if any."""

    _hide_suggestions: bool

    def __init__(
        self,
        ast: DocumentNode,
        schema: GraphQLSchema | None,
        on_error: Callable[[GraphQLError], None],
        hide_suggestions: bool = False,
    ) -> None:
        super().__init__(ast, on_error)
        self.schema = schema
        self._hide_suggestions = hide_suggestions

    @property
    def hide_suggestions(self) -> bool:
        """Whether validation error suggestions are hidden."""
        return self._hide_suggestions


class ValidationContext(ASTValidationContext):
    """Utility class providing a context for validation using a GraphQL schema.

    An instance of this class is passed as the context attribute to all Validators,
    allowing access to commonly useful contextual information from within a validation
    rule.

    :param schema: Schema used to validate the document.
    :param ast: Document AST being validated.
    :param type_info: TypeInfo instance used to track traversal state.
    :param on_error: Callback invoked for each validation error.
    :param hide_suggestions: Whether suggestion text should be omitted from errors.
    :param allow_empty_selection_sets: Whether selection sets on composite types may
        be empty (the default). Deprecated, since empty selection sets are now always
        allowed.
    :param max_fragment_reuse_work: Maximum work from reusing named fragments in one
        operation. Defaults to 50,000 units. This default can be changed by assigning to
        ``graphql.validation.validation_context.MAX_FRAGMENT_REUSE_WORK``.

    >>> from graphql import GraphQLError, TypeInfo, build_schema, parse
    >>> from graphql.validation import ValidationContext
    >>> schema = build_schema('type Query { greeting: String }')
    >>> document = parse('{ greeting }')
    >>> errors = []
    >>> context = ValidationContext(schema, document, TypeInfo(schema), errors.append)
    >>> context.report_error(GraphQLError('Example validation error.'))
    >>> context.schema is schema
    True
    >>> errors[0].message
    'Example validation error.'
    """

    schema: GraphQLSchema
    """The schema being validated against."""

    _type_info: TypeInfo
    _variable_usages: RefMap[NodeWithSelectionSet, list[VariableUsage]]
    _recursive_variable_usages: RefMap[OperationDefinitionNode, list[VariableUsage]]
    _fragment_variable_usages: RefMap[list[FragmentDefinitionNode], list[VariableUsage]]
    _hide_suggestions: bool
    _allow_empty_selection_sets: bool
    _max_fragment_reuse_work: float

    def __init__(
        self,
        schema: GraphQLSchema,
        ast: DocumentNode,
        type_info: TypeInfo,
        on_error: Callable[[GraphQLError], None],
        hide_suggestions: bool = False,
        allow_empty_selection_sets: bool = True,
        max_fragment_reuse_work: float | None = None,
    ) -> None:
        super().__init__(ast, on_error)
        self.schema = schema
        self._type_info = type_info
        self._variable_usages = RefMap()
        self._recursive_variable_usages = RefMap()
        self._fragment_variable_usages = RefMap()
        self._hide_suggestions = hide_suggestions
        self._allow_empty_selection_sets = allow_empty_selection_sets
        self._max_fragment_reuse_work = (
            MAX_FRAGMENT_REUSE_WORK
            if max_fragment_reuse_work is None
            else max_fragment_reuse_work
        )

    @property
    def hide_suggestions(self) -> bool:
        """Whether validation error suggestions are hidden."""
        return self._hide_suggestions

    @property
    def max_fragment_reuse_work(self) -> float:
        """The maximum work allowed for repeated fragment expansions per operation."""
        return self._max_fragment_reuse_work

    @property
    def allow_empty_selection_sets(self) -> bool:
        """Whether empty selection sets on composite types are allowed.

        Deprecated, since empty selection sets are now always allowed.
        """
        return self._allow_empty_selection_sets

    def get_variable_usages(self, node: NodeWithSelectionSet) -> list[VariableUsage]:
        """Get variable usages found directly within the given node.

        :param node: The operation or fragment definition to inspect.
        :returns: Variable usages found directly within this node.

        >>> from graphql import TypeInfo, build_schema, parse
        >>> from graphql.validation import ValidationContext
        >>> schema = build_schema('type Query { greeting(name: String): String }')
        >>> document = parse('query ($name: String) { greeting(name: $name) }')
        >>> operation = document.definitions[0]
        >>> context = ValidationContext(
        ...     schema, document, TypeInfo(schema), lambda error: None)
        >>> usages = context.get_variable_usages(operation)
        >>> usages[0].node.name.value
        'name'
        >>> str(usages[0].type)
        'String'
        """
        usages = self._variable_usages.get(node)
        if usages is None:
            fragment_definition = (
                node if isinstance(node, FragmentDefinitionNode) else None
            )
            usage_visitor = VariableUsageVisitor(self._type_info, fragment_definition)
            visit(node, TypeInfoVisitor(self._type_info, usage_visitor))
            usages = usage_visitor.usages
            self._variable_usages[node] = usages
        return usages

    def get_recursive_variable_usages(
        self, operation: OperationDefinitionNode
    ) -> list[VariableUsage]:
        """Get variable usages for an operation, including referenced fragments.

        :param operation: Operation definition to inspect.
        :returns: Variable usages reachable from the operation.

        >>> from graphql import TypeInfo, build_schema, parse
        >>> from graphql.validation import ValidationContext
        >>> schema = build_schema('''
        ...     type Query { viewer: User }
        ...     type User { name(prefix: String): String }
        ... ''')
        >>> document = parse('''
        ...     query ($prefix: String) { viewer { ...UserName } }
        ...     fragment UserName on User { name(prefix: $prefix) }
        ... ''')
        >>> operation = document.definitions[0]
        >>> context = ValidationContext(
        ...     schema, document, TypeInfo(schema), lambda error: None)
        >>> usages = context.get_recursive_variable_usages(operation)
        >>> [usage.node.name.value for usage in usages]
        ['prefix']
        """
        get_variable_usages = self.get_variable_usages
        if not self.get_fragment_spreads(operation.selection_set):
            return get_variable_usages(operation)

        usages = self._recursive_variable_usages.get(operation)
        if usages is None:
            fragments = self.get_recursively_referenced_fragments(operation)
            fragment_usages = self._fragment_variable_usages.get(fragments)
            spend_fragment_work = self.spend_fragment_work
            if fragment_usages is None:
                spend_fragment_work(fragments)
                fragment_usages = []
                extend_usages = fragment_usages.extend
                for fragment in fragments:
                    local_usages = get_variable_usages(fragment)
                    spend_fragment_work(local_usages)
                    extend_usages(local_usages)
                self._fragment_variable_usages[fragments] = fragment_usages
            spend_fragment_work(fragment_usages)
            usages = get_variable_usages(operation)
            if fragment_usages:
                usages = [*usages, *fragment_usages] if usages else fragment_usages
            self._recursive_variable_usages[operation] = usages
        return usages

    def get_type(self) -> GraphQLOutputType | None:
        """Get the current output type at this point in traversal.

        :returns: The current output type, if known.

        >>> from graphql import (
        ...     TypeInfo, TypeInfoVisitor, Visitor, build_schema, parse, visit)
        >>> from graphql.validation import ValidationContext
        >>> schema = build_schema('type Query { greeting: String }')
        >>> document = parse('{ greeting }')
        >>> type_info = TypeInfo(schema)
        >>> context = ValidationContext(
        ...     schema, document, type_info, lambda error: None)
        >>> class PrintVisitor(Visitor):
        ...     def enter_field(self, *_args):
        ...         print(context.get_type())
        >>> _ = visit(document, TypeInfoVisitor(type_info, PrintVisitor()))
        String
        """
        return self._type_info.get_type()

    def get_parent_type(self) -> GraphQLCompositeType | None:
        """Get the current parent composite type.

        :returns: The current parent composite type, if known.

        >>> from graphql import (
        ...     TypeInfo, TypeInfoVisitor, Visitor, build_schema, parse, visit)
        >>> from graphql.validation import ValidationContext
        >>> schema = build_schema('type Query { greeting: String }')
        >>> document = parse('{ greeting }')
        >>> type_info = TypeInfo(schema)
        >>> context = ValidationContext(
        ...     schema, document, type_info, lambda error: None)
        >>> class PrintVisitor(Visitor):
        ...     def enter_field(self, *_args):
        ...         print(context.get_parent_type().name)
        >>> _ = visit(document, TypeInfoVisitor(type_info, PrintVisitor()))
        Query
        """
        return self._type_info.get_parent_type()

    def get_input_type(self) -> GraphQLInputType | None:
        """Get the current input type at this point in traversal.

        :returns: The current input type, if known.

        >>> from graphql import (
        ...     TypeInfo, TypeInfoVisitor, Visitor, build_schema, parse, visit)
        >>> from graphql.validation import ValidationContext
        >>> schema = build_schema('type Query { reviews(limit: Int): [String] }')
        >>> document = parse('{ reviews(limit: 5) }')
        >>> type_info = TypeInfo(schema)
        >>> context = ValidationContext(
        ...     schema, document, type_info, lambda error: None)
        >>> class PrintVisitor(Visitor):
        ...     def enter_argument(self, *_args):
        ...         print(context.get_input_type())
        >>> _ = visit(document, TypeInfoVisitor(type_info, PrintVisitor()))
        Int
        """
        return self._type_info.get_input_type()

    # Note: continues to expose the closest enclosing valid input type if
    # traversal descends into syntax with no corresponding GraphQL input type.
    def get_parent_input_type(self) -> GraphQLInputType | None:
        """Get the parent input type for the current input position.

        :returns: The parent input type, if known.

        >>> from graphql import (
        ...     TypeInfo, TypeInfoVisitor, Visitor, build_schema, parse, visit)
        >>> from graphql.validation import ValidationContext
        >>> schema = build_schema('''
        ...     input ReviewFilter { stars: Int }
        ...     type Query { reviews(filter: ReviewFilter): [String] }
        ... ''')
        >>> document = parse('{ reviews(filter: { stars: 5 }) }')
        >>> type_info = TypeInfo(schema)
        >>> context = ValidationContext(
        ...     schema, document, type_info, lambda error: None)
        >>> class PrintVisitor(Visitor):
        ...     def enter_object_field(self, *_args):
        ...         print(context.get_parent_input_type())
        >>> _ = visit(document, TypeInfoVisitor(type_info, PrintVisitor()))
        ReviewFilter
        """
        return self._type_info.get_parent_input_type()

    def get_field_def(self) -> GraphQLField | None:
        """Get the current field definition.

        :returns: The current field definition, if known.

        >>> from graphql import (
        ...     TypeInfo, TypeInfoVisitor, Visitor, build_schema, parse, visit)
        >>> from graphql.validation import ValidationContext
        >>> schema = build_schema('type Query { greeting: String }')
        >>> document = parse('{ greeting }')
        >>> type_info = TypeInfo(schema)
        >>> context = ValidationContext(
        ...     schema, document, type_info, lambda error: None)
        >>> class PrintVisitor(Visitor):
        ...     def enter_field(self, *_args):
        ...         print(context.get_field_def().type)
        >>> _ = visit(document, TypeInfoVisitor(type_info, PrintVisitor()))
        String
        """
        return self._type_info.get_field_def()

    def get_directive(self) -> GraphQLDirective | None:
        """Get the current directive definition.

        :returns: The current directive definition, if known.

        >>> from graphql import (
        ...     TypeInfo, TypeInfoVisitor, Visitor, build_schema, parse, visit)
        >>> from graphql.validation import ValidationContext
        >>> schema = build_schema('type Query { greeting: String }')
        >>> document = parse('{ greeting @include(if: true) }')
        >>> type_info = TypeInfo(schema)
        >>> context = ValidationContext(
        ...     schema, document, type_info, lambda error: None)
        >>> class PrintVisitor(Visitor):
        ...     def enter_directive(self, *_args):
        ...         print(context.get_directive().name)
        >>> _ = visit(document, TypeInfoVisitor(type_info, PrintVisitor()))
        include
        """
        return self._type_info.get_directive()

    def get_argument(self) -> GraphQLArgument | None:
        """Get the current argument definition.

        :returns: The current argument definition, if known.

        >>> from graphql import (
        ...     TypeInfo, TypeInfoVisitor, Visitor, build_schema, parse, visit)
        >>> from graphql.validation import ValidationContext
        >>> schema = build_schema('type Query { reviews(limit: Int): [String] }')
        >>> document = parse('{ reviews(limit: 5) }')
        >>> type_info = TypeInfo(schema)
        >>> context = ValidationContext(
        ...     schema, document, type_info, lambda error: None)
        >>> class PrintVisitor(Visitor):
        ...     def enter_argument(self, *_args):
        ...         print(context.get_argument().type)
        >>> _ = visit(document, TypeInfoVisitor(type_info, PrintVisitor()))
        Int
        """
        return self._type_info.get_argument()

    def get_fragment_signature(self) -> FragmentSignature | None:
        """Get the fragment signature referenced by the current fragment spread.

        :returns: The referenced fragment signature, if available.

        >>> from graphql import (
        ...     TypeInfo, TypeInfoVisitor, Visitor, build_schema, parse, visit)
        >>> from graphql.validation import ValidationContext
        >>> schema = build_schema('type Query { greeting: String }')
        >>> document = parse(
        ...     '{ ...GreetingFields } fragment GreetingFields on Query { greeting }',
        ...     experimental_fragment_arguments=True,
        ... )
        >>> type_info = TypeInfo(schema)
        >>> context = ValidationContext(
        ...     schema, document, type_info, lambda error: None)
        >>> class PrintVisitor(Visitor):
        ...     def enter_fragment_spread(self, *_args):
        ...         print(context.get_fragment_signature().definition.name.value)
        >>> _ = visit(document, TypeInfoVisitor(type_info, PrintVisitor()))
        GreetingFields
        """
        return self._type_info.get_fragment_signature()

    def get_fragment_signature_by_name(self) -> FragmentSignatureByNameFn:
        """Get the function used to look up fragment signatures by name.

        :returns: A function that maps fragment names to fragment signatures.

        >>> from graphql import (
        ...     TypeInfo, TypeInfoVisitor, Visitor, build_schema, parse, visit)
        >>> from graphql.validation import ValidationContext
        >>> schema = build_schema('type Query { greeting: String }')
        >>> document = parse(
        ...     '{ ...GreetingFields } fragment GreetingFields on Query { greeting }',
        ...     experimental_fragment_arguments=True,
        ... )
        >>> type_info = TypeInfo(schema)
        >>> context = ValidationContext(
        ...     schema, document, type_info, lambda error: None)
        >>> class PrintVisitor(Visitor):
        ...     def enter_document(self, *_args):
        ...         get_fragment_signature = context.get_fragment_signature_by_name()
        ...         signature = get_fragment_signature('GreetingFields')
        ...         print(signature.definition.name.value)
        >>> _ = visit(document, TypeInfoVisitor(type_info, PrintVisitor()))
        GreetingFields
        """
        return self._type_info.get_fragment_signature_by_name()

    def get_enum_value(self) -> GraphQLEnumValue | None:
        """Get the current enum value definition.

        :returns: The current enum value definition, if known.

        >>> from graphql import (
        ...     TypeInfo, TypeInfoVisitor, Visitor, build_schema, parse, visit)
        >>> from graphql.validation import ValidationContext
        >>> schema = build_schema('''
        ...     enum Sort { NEWEST OLDEST }
        ...     type Query { reviews(sort: Sort): [String] }
        ... ''')
        >>> document = parse('{ reviews(sort: OLDEST) }')
        >>> type_info = TypeInfo(schema)
        >>> context = ValidationContext(
        ...     schema, document, type_info, lambda error: None)
        >>> class PrintVisitor(Visitor):
        ...     def enter_enum_value(self, *_args):
        ...         print(context.get_enum_value().value)
        >>> _ = visit(document, TypeInfoVisitor(type_info, PrintVisitor()))
        OLDEST
        """
        return self._type_info.get_enum_value()
