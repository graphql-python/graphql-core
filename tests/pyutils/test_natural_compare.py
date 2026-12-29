from graphql.pyutils import natural_comparison_key

key = natural_comparison_key


def describe_natural_compare():
    def handles_empty_strings():
        assert key("") < key("a")
        assert key("") < key("1")

    def handles_strings_of_different_length():
        assert key("A") < key("AA")
        assert key("A1") < key("A1A")

    def handles_numbers():
        assert key("1") < key("2")
        assert key("2") < key("11")
        assert key("19") < key("20")

    def handles_numbers_larger_than_the_maximum_safe_integer_in_javascript():
        assert key("field9007199254740992") < key("field9007199254740993")

    def handles_numbers_with_too_many_digits_for_an_integer_conversion():
        digits = "1" * 5000
        assert key(f"a{digits}1") < key(f"a{digits}2") < key(f"a{digits}10")
        assert key(f"a{digits}b") < key(f"a{digits}c")
        assert key(f"a2{digits}") < key(f"a3{digits}")

    def compares_numbers_with_other_characters():
        assert key("a!") < key("a0") < key("a1") < key("a9") < key("aA") < key("a_")
        assert key("a10") < key("aa")
        assert key("a10") < key("a10a") < key("a10b")

    def handles_numbers_with_leading_zeros():
        assert key("0") < key("00")
        assert key("a010") < key("a9")
        assert key("02") < key("11")
        assert key("011") < key("200")

    def handles_numbers_embedded_into_names():
        assert key("a0a") < key("a9a")
        assert key("a00a") < key("a09a")
        assert key("a0a1") < key("a0a9")
        assert key("a10a11a") < key("a10a19a")
        assert key("a10a11a") < key("a10a11b")
