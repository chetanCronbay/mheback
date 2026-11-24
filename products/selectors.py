"""Shared product querysets.

Keeps the "who can see which products" rules in one place so the product list,
the category location endpoints and the location sections all agree.
"""
from django.db.models import Case, IntegerField, Q, QuerySet, When

from users.models import Role
from .models import Product


def public_products_q() -> Q:
    """Products visible to the public catalog."""
    return Q(
        user__role__id=Role.VENDOR,
        user__is_active=True,
        is_active=True,
        status='approved',
    )


def visible_products_for(user, queryset: QuerySet = None) -> QuerySet:
    """Filter products to what `user` may see.

    - Anonymous and regular users see the public catalog.
    - Admins see everything.
    - Vendors see their own products plus the public catalog.
    """
    if queryset is None:
        queryset = Product.objects.all()

    if not user or not user.is_authenticated:
        return queryset.filter(public_products_q()).order_by('-updated_at')

    if hasattr(user, 'role') and user.role.id == Role.ADMIN:
        return queryset

    if hasattr(user, 'role') and user.role.name == 'Vendor':
        return queryset.filter(Q(user=user) | public_products_q()).order_by('-updated_at')

    return queryset.filter(public_products_q()).order_by('-updated_at')


def is_admin(user) -> bool:
    return bool(user and user.is_authenticated and hasattr(user, 'role') and user.role.id == Role.ADMIN)


def ranked_product_search(queryset: QuerySet, query: str, *ordering: str) -> QuerySet:
    """Products matching every word of `query`, most relevant first (then `ordering`).

    Relevance: the exact name; a product of that kind (category/subcategory) named for it;
    any product of that kind; a name that mentions it; a name with all its words; the brand
    (vendor), model or manufacturer; only the description last. So "forklift" lists the
    forklifts before spare parts named "Forklift tyres", and those before parts that only
    mention forklifts in their description.
    """
    from users.models import Vendor

    words = query.split()[:8]
    if not words:
        return queryset

    def brand_matches(text):
        return Q(user__in=Vendor.objects.filter(brand__icontains=text).values('user'))

    for word in words:
        queryset = queryset.filter(
            Q(name__icontains=word) | Q(model__icontains=word) | Q(manufacturer__icontains=word)
            | Q(category__name__icontains=word) | Q(subcategory__name__icontains=word)
            | brand_matches(word) | Q(description__icontains=word)
        )
    name_has_all_words = Q()
    for word in words:
        name_has_all_words &= Q(name__icontains=word)
    of_that_kind = Q(category__name__icontains=query) | Q(subcategory__name__icontains=query)
    rank = Case(
        When(name__iexact=query, then=0),
        When(of_that_kind & Q(name__icontains=query), then=1),
        When(of_that_kind, then=2),
        When(name__icontains=query, then=3),
        When(name_has_all_words, then=4),
        When(Q(model__icontains=query) | Q(manufacturer__icontains=query) | brand_matches(query), then=5),
        default=6,
        output_field=IntegerField(),
    )
    return queryset.annotate(search_rank=rank).order_by('search_rank', *ordering)
