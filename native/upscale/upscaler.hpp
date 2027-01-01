#pragma once
#include "ark_upscale.h"

#include <functional>
#include <gpu.h>
#include <memory>
#include <mutex>
#include <net.h>
#include <string>
#include <vector>

struct Network {
    ncnn::Net net;
    int margin = 0; // input texels a tile needs around its centre
    bool gpu = false;
    bool stack = false; // one input channel: the planes run one below the other. Else all three together.
};

struct ark_upscaler {
    ncnn::VulkanDevice* device = nullptr;
    ncnn::Option option;
    std::string models, cache;
    int threads = 1, memory_mb = 0;
    bool verified = false; // the networks gave right answers on this driver before
    std::mutex loading, gpu; // gpu: one tile at a time on the device, whoever asks
    std::unique_ptr<Network> networks[2];
    std::unique_ptr<ncnn::Pipeline> bc7;
    std::vector<unsigned char> compiled; // what the cache file holds

    Network& network(int mode);
    int tile(const Network& network) const;
    void remember(); // writes the shaders compiled so far to the cache file
    ~ark_upscaler();
};

struct Failure { std::string text; };
struct Cancelled {};
int guarded(const std::function<void()>& action); // runs an API call: exceptions become a result and ark_error()
void parallel(int threads, int count, const std::function<void(int)>& body);
