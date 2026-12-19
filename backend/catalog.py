import os

GROUPS = [
    {"id": "nature", "title": "Nature", "sounds": ["rain", "storm", "wind", "waves", "stream", "birds", "summer-night"]},
    {"id": "travel", "title": "Travel", "sounds": ["train", "boat", "city"]},
    {"id": "interiors", "title": "Interiors", "sounds": ["coffee-shop", "fireplace"]},
    {"id": "noise", "title": "Noise", "sounds": ["pink-noise", "white-noise"]},
]

FILE_SOUNDS = [
    ("rain", "Rain", "rain.ogg"),
    ("storm", "Storm", "storm.ogg"),
    ("wind", "Wind", "wind.ogg"),
    ("waves", "Waves", "waves.ogg"),
    ("stream", "Stream", "stream.ogg"),
    ("birds", "Birds", "birds.ogg"),
    ("summer-night", "Summer Night", "summer-night.ogg"),
    ("train", "Train", "train.ogg"),
    ("boat", "Boat", "boat.ogg"),
    ("city", "City", "city.ogg"),
    ("coffee-shop", "Coffee Shop", "coffee-shop.ogg"),
    ("fireplace", "Fireplace", "fireplace.ogg"),
]


def built_in_sounds(asset_directory):
    sounds = [
        {
            "id": sound_id,
            "title": title,
            "type": "file",
            "path": os.path.join(asset_directory, filename),
        }
        for sound_id, title, filename in FILE_SOUNDS
    ]
    sounds.append({"id": "pink-noise", "title": "Pink Noise", "type": "noise", "wave": "pink-noise"})
    sounds.append({"id": "white-noise", "title": "White Noise", "type": "noise", "wave": "white-noise"})
    return sounds


def groups_with_sounds(asset_directory, custom_sounds=None):
    custom = custom_sounds or []
    built_ins = built_in_sounds(asset_directory)
    by_id = {sound["id"]: sound for sound in built_ins}
    result = [
        {
            **group,
            "sounds": [by_id[sound_id] for sound_id in group["sounds"] if sound_id in by_id],
        }
        for group in GROUPS
    ]
    if custom:
        result.append(
            {
                "id": "custom",
                "title": "Custom",
                "sounds": [
                    {
                        "id": sound["id"],
                        "title": sound["name"],
                        "type": "file",
                        "path": sound["path"],
                        "custom": True,
                    }
                    for sound in custom
                ],
            }
        )
    return result


def all_sound_specs(asset_directory, custom_sounds=None):
    specs = []
    for group in groups_with_sounds(asset_directory, custom_sounds):
        specs.extend(group["sounds"])
    return specs
