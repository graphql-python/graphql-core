# Contributing to GraphQL-core

Thank you for your interest in GraphQL-core! I maintain this project in my spare time. These guidelines make it easier for me to review your contribution.

GraphQL-core is a Python port of [GraphQL.js](https://github.com/graphql/graphql-js) and follows it as closely as possible. Every deviation makes it harder to keep the two projects in sync, so "GraphQL.js does it the same way" is usually the best argument for a change, and "GraphQL.js does it differently" the most common reason for rejecting one.

## Security problems

Please do not open a public issue or pull request for a vulnerability. Follow the [security policy](SECURITY.md) instead.

## Bug fixes and documentation corrections

You can open a pull request for a bug fix directly, without opening an issue first. Please include:

- a test that fails without the fix and passes with it,
- a note on how GraphQL.js behaves in the same case, with a link to the relevant code or test.

If GraphQL.js has the same bug, please report it or fix it there first. I will then port the fix. If you only want to report a bug, open an issue with a small runnable example.

Please also check that the bug still exists on the `main` branch and that there is no open pull request for it yet.

Documentation corrections can be sent directly as well.

## Everything else

For everything else, such as new features, changes in behavior, refactorings or performance improvements, please **open an issue first and wait for my OK** before you send a pull request. This avoids work on changes that I cannot accept, or that are already on their way from GraphQL.js.

- Features that are not specific to Python should be proposed to [GraphQL.js](https://github.com/graphql/graphql-js/issues). Additional features and incompatible changes are only accepted in rare cases and need a compelling reason.
- For performance improvements, show benchmark results from before and after the change. The gain must justify the added complexity and any deviation from GraphQL.js.

## Pull requests

- Keep each pull request small and limited to one problem.
- Please have no more than two pull requests open at the same time.
- Make sure that the tests and linters pass. The [README](README.md#development) explains how to set up the project and run the tests. With [tox](https://tox.wiki/) you can run all the checks.

## Use of AI tools

You may use AI tools, but you are responsible for what you submit:

- Say in the pull request or issue that you used them, and for what.
- Check everything yourself before you submit it, including any claims about GraphQL.js or the GraphQL specification.
- Be able to explain your submission and to answer questions about it yourself.

## What to expect

Reviews can take some time. If an issue or pull request does not follow these guidelines, I may close it without a detailed review. You are welcome to come back with an improved version.
