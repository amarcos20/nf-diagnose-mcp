include { SUB } from "./modules/sub.nf"
workflow { SUB(channel.of("a")) }
