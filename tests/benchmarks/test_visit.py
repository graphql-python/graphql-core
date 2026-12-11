import pytest

from graphql import parse
from graphql.language import ParallelVisitor, Visitor, visit

from ..fixtures import big_schema_sdl  # noqa: F401


class DummyVisitor(Visitor):
    @staticmethod
    def enter(*args):
        pass

    @staticmethod
    def leave(*args):
        pass


@pytest.mark.parametrize("warm", [False, True], ids=["cold", "warm"])
def test_visit_all_ast_nodes(benchmark, big_schema_sdl, warm):  # noqa: F811
    document_ast = parse(big_schema_sdl)

    def setup():
        visitor = DummyVisitor()
        if warm:
            visit(document_ast, visitor)
        return (document_ast, visitor), {}

    assert benchmark.pedantic(visit, setup=setup, rounds=100) is document_ast


@pytest.mark.parametrize("warm", [False, True], ids=["cold", "warm"])
def test_visit_all_ast_nodes_in_parallel(benchmark, big_schema_sdl, warm):  # noqa: F811
    document_ast = parse(big_schema_sdl)

    def setup():
        visitor = DummyVisitor()
        parallel_visitor = ParallelVisitor([visitor] * 25)
        if warm:
            visit(document_ast, parallel_visitor)
        return (document_ast, parallel_visitor), {}

    assert benchmark.pedantic(visit, setup=setup, rounds=100) is document_ast
