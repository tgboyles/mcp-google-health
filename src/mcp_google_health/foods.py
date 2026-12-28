"""Finding foods in Google's food list."""
from .metrics import rounded

MAX_PAGES = 20
MAX_RESULTS = 25


def nutrient(value, name):
    """Return the grams of one nutrient in a food or a logged meal."""
    return next((item.get("quantity", {}).get("grams") for item in value.get("nutrients", [])
                 if item.get("nutrient") == name), None)


def nutrition(value):
    sodium = nutrient(value, "SODIUM")
    return {
        "protein_g": rounded(nutrient(value, "PROTEIN")),
        "carbs_g": rounded(value.get("totalCarbohydrate", {}).get("grams")),
        "fat_g": rounded(value.get("totalFat", {}).get("grams")),
        "fiber_g": rounded(nutrient(value, "DIETARY_FIBER")),
        "sugar_g": rounded(nutrient(value, "SUGAR")),
        "saturated_fat_g": rounded(nutrient(value, "SATURATED_FAT")),
        "sodium_mg": None if sodium is None else rounded(sodium * 1000, 0)}


def _serving(serving):
    return {"unit_id": serving.get("foodMeasurementUnit"),
            "unit": serving.get("foodMeasurementUnitDisplayName"),
            "amount": serving.get("amount")}


def _describe(name, food):
    default = food.get("defaultServing", {})
    calories = next((food[key].get("kcal") for key in ("energyAvg", "energyMax", "energyMin")
                     if key in food), None)
    others = [_serving(s) for s in food.get("servings", [])
              if s.get("foodMeasurementUnit") != default.get("foodMeasurementUnit")]
    return {"food_id": name, "name": food.get("displayName"), "brand": food.get("brand"),
            "serving": _serving(default),
            "per_serving": {"calories": rounded(calories, 0), **nutrition(food)},
            "other_servings": others}


async def search(client, query):
    """Find foods whose name or brand has every word in the query.

    The API can only list foods, not search them, so this reads the list and
    stops after MAX_PAGES pages.
    """
    words, found, complete = query.lower().split(), [], True
    async for page in client.foods(MAX_PAGES):
        if page is None:
            complete = False
            break
        for name, food in page:
            title = f"{food.get('displayName', '')} {food.get('brand', '')}".lower()
            if all(word in title for word in words):
                found.append((name, food))
    # The shortest name is usually the plain food.
    found.sort(key=lambda item: len(item[1].get("displayName", "")))
    return {"foods": [_describe(*item) for item in found[:MAX_RESULTS]],
            "matches": len(found), "searched_whole_list": complete}
