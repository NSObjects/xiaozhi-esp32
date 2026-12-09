#include "emoji_collection.h"

#include <esp_log.h>

#define TAG "EmojiCollection"

void EmojiCollection::AddEmoji(const std::string& name, LvglImage* image) {
    emoji_collection_[name] = image;
}

const LvglImage* EmojiCollection::GetEmojiImage(const char* name) {
    auto it = emoji_collection_.find(name);
    if (it != emoji_collection_.end()) {
        return it->second;
    }

    ESP_LOGW(TAG, "Emoji not found: %s", name);
    return nullptr;
}

std::vector<std::string> EmojiCollection::GetEmojiNames() const {
    std::vector<std::string> names;
    for (const auto& [name, image] : emoji_collection_) {
        if (image != nullptr && image->image_dsc() != nullptr) {
            names.push_back(name);
        }
    }
    return names;
}

EmojiCollection::~EmojiCollection() {
    for (auto it = emoji_collection_.begin(); it != emoji_collection_.end(); ++it) {
        delete it->second;
    }
    emoji_collection_.clear();
}
