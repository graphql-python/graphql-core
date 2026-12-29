Validation
==========

.. currentmodule:: graphql.validation

.. automodule:: graphql.validation
   :no-members:
   :no-inherited-members:

.. autofunction:: validate

.. autoclass:: ASTValidationContext

.. autoclass:: ASTValidationRule

.. autoclass:: SDLValidationContext

.. autoclass:: SDLValidationRule

.. autoclass:: ValidationContext

.. autoclass:: ValidationRule



Rules
-----

.. module:: graphql.validation.rules
.. currentmodule:: graphql.validation

.. data:: specified_rules

   A tuple with all validation rules defined by the GraphQL specification

.. data:: recommended_rules

   A tuple with validation rules that are not part of the GraphQL specification,
   but recommended to be used, like limiting the depth of introspection queries

**Spec Section: "Defer And Stream Directive Labels Are Unique"**

.. autoclass:: DeferStreamDirectiveLabel

**Spec Section: "Defer And Stream Directives Are Used On Valid Root Field"**

.. autoclass:: DeferStreamDirectiveOnRootField

**Spec Section: "Defer And Stream Directives Are Used On Valid Operations"**

.. autoclass:: DeferStreamDirectiveOnValidOperationsRule

**Spec Section: "Executable Definitions"**

.. autoclass:: ExecutableDefinitionsRule

**Spec Section: "Field Selections on Objects, Interfaces, and Unions Types"**

.. autoclass:: FieldsOnCorrectTypeRule

**Spec Section: "Fragments on Composite Types"**

.. autoclass:: FragmentsOnCompositeTypesRule

**Spec Section: "Argument Names"**

.. autoclass:: KnownArgumentNamesRule

**Spec Section: "Directives Are Defined"**

.. autoclass:: KnownDirectivesRule

**Spec Section: "Fragment spread target defined"**

.. autoclass:: KnownFragmentNamesRule

**Spec Section: "Operation Type Existence"**

.. autoclass:: KnownOperationTypesRule

**Spec Section: "Fragment Spread Type Existence"**

.. autoclass:: KnownTypeNamesRule

**Spec Section: "Lone Anonymous Operation"**

.. autoclass:: LoneAnonymousOperationRule

**Spec Section: "Fragments must not form cycles"**

.. autoclass:: NoFragmentCyclesRule

**Spec Section: "All Variable Used Defined"**

.. autoclass:: NoUndefinedVariablesRule

**Spec Section: "Fragments must be used"**

.. autoclass:: NoUnusedFragmentsRule

**Spec Section: "All Variables Used"**

.. autoclass:: NoUnusedVariablesRule

**Spec Section: "Field Selection Merging"**

.. autoclass:: OverlappingFieldsCanBeMergedRule

.. currentmodule:: graphql.validation.rules.overlapping_fields_can_be_merged

.. data:: MAX_COMPLEXITY_BUDGET

   The amount of work that :class:`~graphql.validation.OverlappingFieldsCanBeMergedRule`
   may do for one document, 500,000 units by default.

   Comparing fields and following fragments uses up this budget. When it is exhausted,
   the validation is aborted, and the last error returned by
   :func:`~graphql.validation.validate` is "Validation aborted." Realistic queries stay
   far below the default. To change the budget, assign a new value to this module
   attribute before validating::

       from graphql.validation.rules import overlapping_fields_can_be_merged

       overlapping_fields_can_be_merged.MAX_COMPLEXITY_BUDGET = 1_000_000

.. data:: MAX_FIELD_COMPARISONS

   Deprecated, use :data:`MAX_COMPLEXITY_BUDGET` instead. If this is changed, a
   :class:`DeprecationWarning` is issued and the budget is twice its value, because a
   comparison of two fields costs two units of the budget.

.. currentmodule:: graphql.validation

**Spec Section: "Fragment spread is possible"**

.. autoclass:: PossibleFragmentSpreadsRule

**Spec Section: "Argument Optionality"**

.. autoclass:: ProvidedRequiredArgumentsRule

**Spec Section: "Leaf Field Selections"**

.. autoclass:: ScalarLeafsRule

**Spec Section: "Subscriptions with Single Root Field"**

.. autoclass:: SingleFieldSubscriptionsRule

**Spec Section: "Stream Directives Are Used On List Fields"**

.. autoclass:: StreamDirectiveOnListField

**Spec Section: "Argument Uniqueness"**

.. autoclass:: UniqueArgumentNamesRule

**Spec Section: "Directives Are Unique Per Location"**

.. autoclass:: UniqueDirectivesPerLocationRule

**Spec Section: "Fragment Name Uniqueness"**

.. autoclass:: UniqueFragmentNamesRule

**Spec Section: "Input Object Field Uniqueness"**

.. autoclass:: UniqueInputFieldNamesRule

**Spec Section: "Operation Name Uniqueness"**

.. autoclass:: UniqueOperationNamesRule

**Spec Section: "Variable Uniqueness"**

.. autoclass:: UniqueVariableNamesRule

**Spec Section: "Value Type Correctness"**

.. autoclass:: ValuesOfCorrectTypeRule

**Spec Section: "Variables are Input Types"**

.. autoclass:: VariablesAreInputTypesRule

**Spec Section: "All Variable Usages Are Allowed"**

.. autoclass:: VariablesInAllowedPositionRule

**No spec section: "Maximum fragment reuse"**

.. autoclass:: MaxFragmentReuseRule

**No spec section: "Maximum introspection depth"**

.. autoclass:: MaxIntrospectionDepthRule

**SDL-specific validation rules**

.. autoclass:: LoneSchemaDefinitionRule
.. autoclass:: UniqueOperationTypesRule
.. autoclass:: UniqueTypeNamesRule
.. autoclass:: UniqueEnumValueNamesRule
.. autoclass:: UniqueFieldDefinitionNamesRule
.. autoclass:: UniqueArgumentDefinitionNamesRule
.. autoclass:: UniqueDirectiveNamesRule
.. autoclass:: PossibleTypeExtensionsRule

**Custom validation rules (not part of the specification)**

.. autoclass:: NoDeprecatedCustomRule
.. autoclass:: NoSchemaIntrospectionCustomRule
