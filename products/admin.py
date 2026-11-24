from django.contrib import admin
from .models import (
    Category, Subcategory, Product,
    Cart, Wishlist, Quote, Rental,
    Location,
)


@admin.register(Location)
class LocationAdmin(admin.ModelAdmin):
    list_display = ('name', 'state', 'slug', 'parent', 'is_active', 'sort_order', 'updated_at')
    list_editable = ('is_active', 'sort_order')
    list_filter = ('is_active', 'state')
    search_fields = ('name', 'state', 'slug', 'aliases')
    ordering = ('id',)  # preloaded biggest first
    prepopulated_fields = {'slug': ('name',)}
    autocomplete_fields = ('parent',)


# Register your models here.
@admin.register(Category)
class CategoryAdmin(admin.ModelAdmin):
    list_display = ('name', 'description', 'created_at', 'updated_at')
    search_fields = ('name', 'description')

@admin.register(Subcategory)
class SubcategoryAdmin(admin.ModelAdmin):
    list_display = ('name', 'category', 'description', 'created_at', 'updated_at')
    list_filter = ('category',)
    search_fields = ('name', 'description')

@admin.register(Product)
class ProductAdmin(admin.ModelAdmin):
    list_display = ('name', 'user', 'category', 'subcategory', 'price', 'created_at')
    list_filter = ('category', 'subcategory', 'user', 'locations')
    search_fields = ('name', 'description', 'manufacturer', 'model')
    filter_horizontal = ('locations',)

@admin.register(Cart)
class CartAdmin(admin.ModelAdmin):
    list_display = ('user', 'product', 'quantity', 'created_at')
    list_filter = ('user',)
    search_fields = ('user__username', 'product__name')

@admin.register(Wishlist)
class WishlistAdmin(admin.ModelAdmin):
    list_display = ('user', 'product', 'created_at')
    list_filter = ('user',)
    search_fields = ('user__username', 'product__name')

@admin.register(Quote)
class QuoteAdmin(admin.ModelAdmin):
    list_display = ('user', 'product', 'status', 'created_at')
    list_filter = ('status', 'user')
    search_fields = ('user__username', 'product__name', 'message')

@admin.register(Rental)
class RentalAdmin(admin.ModelAdmin):
    list_display = ('user', 'product', 'start_date', 'end_date', 'status', 'created_at')
    list_filter = ('status', 'user')
    search_fields = ('user__username', 'product__name', 'notes')

