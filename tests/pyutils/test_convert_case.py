from graphql.pyutils import camel_to_snake, snake_to_camel


def describe_camel_to_snake():
    def converts_typical_names():
        assert camel_to_snake("CamelCase") == "camel_case"
        assert (
            camel_to_snake("InputObjectTypeExtensionNode")
            == "input_object_type_extension_node"
        )
        assert camel_to_snake("CamelToSnake") == "camel_to_snake"

    def may_start_with_lowercase():
        assert camel_to_snake("camelCase") == "camel_case"

    def works_with_acronyms():
        assert camel_to_snake("SlowXMLParser") == "slow_xml_parser"
        assert camel_to_snake("FastGraphQLParser") == "fast_graph_ql_parser"
        assert camel_to_snake("AB") == "ab"
        assert camel_to_snake("myHTTPResponse") == "my_http_response"
        assert camel_to_snake("userID") == "user_id"
        assert camel_to_snake("HTTP") == "http"

    def works_with_numbers():
        assert camel_to_snake("Python3Script") == "python3_script"
        assert camel_to_snake("sha256Hash") == "sha256_hash"
        assert camel_to_snake("camel2snake") == "camel2snake"
        assert camel_to_snake("V2API") == "v2_api"
        assert camel_to_snake("SHA256") == "sha256"
        assert camel_to_snake("B2BOrder") == "b2_b_order"

    def keeps_already_snake():
        assert camel_to_snake("snake_case") == "snake_case"
        assert camel_to_snake("SNAKE_CASE") == "snake_case"

    def handles_empty_string():
        assert camel_to_snake("") == ""

    def handles_single_character():
        assert camel_to_snake("A") == "a"
        assert camel_to_snake("a") == "a"

    def preserves_leading_and_trailing_underscores():
        assert camel_to_snake("_Private") == "_private"
        assert camel_to_snake("CamelCase_") == "camel_case_"


def describe_snake_to_camel():
    def converts_typical_names():
        assert snake_to_camel("snake_case") == "SnakeCase"
        assert (
            snake_to_camel("input_object_type_extension_node")
            == "InputObjectTypeExtensionNode"
        )
        assert snake_to_camel("snake_to_camel") == "SnakeToCamel"

    def may_start_with_uppercase():
        assert snake_to_camel("Snake_case") == "SnakeCase"

    def works_with_acronyms():
        assert snake_to_camel("slow_xml_parser") == "SlowXmlParser"
        assert snake_to_camel("fast_graph_ql_parser") == "FastGraphQlParser"

    def works_with_numbers():
        assert snake_to_camel("python3_script") == "Python3Script"
        assert snake_to_camel("sha256_hash") == "Sha256Hash"
        assert snake_to_camel("snake2camel") == "Snake2camel"

    def keeps_already_camel():
        assert snake_to_camel("CamelCase") == "CamelCase"

    def can_produce_lower_camel_case():
        assert snake_to_camel("snake_case", upper=False) == "snakeCase"
        assert (
            snake_to_camel("input_object_type_extension_node", False)
            == "inputObjectTypeExtensionNode"
        )

    def handles_empty_string():
        assert snake_to_camel("") == ""

    def handles_single_character():
        assert snake_to_camel("a") == "A"

    def preserves_trailing_underscore():
        assert snake_to_camel("snake_case_") == "SnakeCase_"
