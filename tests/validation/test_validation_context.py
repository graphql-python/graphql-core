from graphql.language import OperationDefinitionNode, parse
from graphql.validation import ASTValidationContext


def describe_validation_context():
    def collects_shared_fragments_once_across_selected_operations():
        doc = parse(
            """
            query First { ...A ...Missing }
            query Second { ...B }
            query Other { ...C }
            fragment A on Query { ...Shared }
            fragment B on Query { ...Shared }
            fragment C on Query { name }
            fragment Shared on Query { name }
            """
        )
        context = ASTValidationContext(doc, lambda _error: None)
        operations = [
            definition
            for definition in doc.definitions
            if isinstance(definition, OperationDefinitionNode)
        ]
        get_fragments = context.get_recursively_referenced_fragments_for_operations
        fragments = get_fragments(operations[:2])
        assert [fragment.name.value for fragment in fragments] == ["A", "B", "Shared"]
        assert get_fragments() is get_fragments(operations)
